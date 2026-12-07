import base64
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional
from urllib.parse import unquote

import boto3
import jwt
from botocore.client import Config
from botocore.exceptions import ClientError
from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from influxdb_client import InfluxDBClient

router = APIRouter(prefix="/api/consulta", tags=["Consulta Integrada"])
security = HTTPBearer(auto_error=False)

# Configurações JWT (validação local assimétrica RS256)
JWT_ALGORITHM = os.getenv("JWT_ALGORITHM", "RS256")
_RAW_PUBLIC_KEY = os.getenv("JWT_PUBLIC_KEY", "").strip()
JWT_PUBLIC_KEY = (
    base64.b64decode(_RAW_PUBLIC_KEY).decode("utf-8")
    if _RAW_PUBLIC_KEY and not _RAW_PUBLIC_KEY.startswith("-----BEGIN")
    else _RAW_PUBLIC_KEY.replace("\\n", "\n")
)

# Configurações InfluxDB 2 - Exclusivo de LEITURA
INFLUXDB_URL = os.getenv("INFLUXDB_URL", "http://influxdb:8086").strip()
INFLUXDB_ORG = os.getenv("INFLUXDB_ORG", "agro").strip()
INFLUXDB_BUCKET = os.getenv("INFLUXDB_BUCKET", "horticultura").strip()
INFLUXDB_READ_TOKEN = (os.getenv("INFLUXDB_READ_TOKEN") or "").strip()

# Configurações SeaweedFS (S3) - Instância exclusiva de LEITURA (client_reader)
SEAWEED_ENDPOINT = os.getenv("SEAWEED_ENDPOINT", "http://seaweedfs:8333").strip()
SEAWEED_BUCKET = os.getenv("SEAWEED_BUCKET", "fotos-estufa").strip()
SEAWEED_READ_KEY = (os.getenv("SEAWEED_READ_KEY") or "").strip()
SEAWEED_READ_SECRET = (os.getenv("SEAWEED_READ_SECRET") or "").strip()

s3_reader_client = boto3.client(
    "s3",
    endpoint_url=SEAWEED_ENDPOINT,
    aws_access_key_id=SEAWEED_READ_KEY,
    aws_secret_access_key=SEAWEED_READ_SECRET,
    config=Config(signature_version="s3v4", s3={"addressing_style": "path"}),
    region_name="us-east-1",
)

# Configurações SeaweedFS (S3) - Instância exclusiva de ESCRITA/EXCLUSÃO (admin_writer)
SEAWEED_WRITE_KEY = (os.getenv("SEAWEED_WRITE_KEY") or "").strip()
SEAWEED_WRITE_SECRET = (os.getenv("SEAWEED_WRITE_SECRET") or "").strip()

s3_writer_client = boto3.client(
    "s3",
    endpoint_url=SEAWEED_ENDPOINT,
    aws_access_key_id=SEAWEED_WRITE_KEY,
    aws_secret_access_key=SEAWEED_WRITE_SECRET,
    config=Config(signature_version="s3v4", s3={"addressing_style": "path"}),
    region_name="us-east-1",
)

TOLERANCIA_PAREAMENTO_SEGUNDOS = 300  # ±5 minutos


def validar_token_jwt(token: str) -> dict:
    if not JWT_PUBLIC_KEY:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="JWT_PUBLIC_KEY não configurada no serviço de consulta.",
        )
    try:
        return jwt.decode(token, JWT_PUBLIC_KEY, algorithms=[JWT_ALGORITHM])
    except jwt.ExpiredSignatureError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token expirado.",
        )
    except jwt.InvalidTokenError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token inválido.",
        )


def require_authenticated_user(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(security),
) -> dict:
    """Permite acesso a qualquer usuário autenticado (role 'cliente', 'user' ou 'admin')."""
    if not credentials or not credentials.credentials:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token de autenticação não fornecido.",
        )
    return validar_token_jwt(credentials.credentials)


def require_admin_user(
    usuario: dict = Depends(require_authenticated_user),
) -> dict:
    """Restringe operações destrutivas apenas a administradores."""
    if usuario.get("role") != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Acesso negado: apenas administradores podem excluir fotos.",
        )
    return usuario


def parse_iso_utc(valor: str, nome_campo: str) -> datetime:
    try:
        dt = datetime.fromisoformat(valor.strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Parâmetro '{nome_campo}' inválido. Use formato ISO-8601 (ex: 2026-12-06T20:00:00Z).",
        )


def consultar_medicoes_influx(inicio: datetime, fim: datetime) -> list[dict]:
    if not INFLUXDB_READ_TOKEN:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="INFLUXDB_READ_TOKEN não configurado no serviço de consulta.",
        )

    start_iso = inicio.strftime("%Y-%m-%dT%H:%M:%SZ")
    stop_iso = fim.strftime("%Y-%m-%dT%H:%M:%SZ")

    flux_query = f"""
    from(bucket: "{INFLUXDB_BUCKET}")
      |> range(start: {start_iso}, stop: {stop_iso})
      |> filter(fn: (r) => r["_measurement"] == "measurements")
      |> filter(fn: (r) => r["_field"] == "temperature" or r["_field"] == "humidity" or r["_field"] == "pressure" or r["_field"] == "rssi")
      |> pivot(rowKey:["_time"], columnKey: ["_field"], valueColumn: "_value")
      |> sort(columns: ["_time"], desc: false)
    """

    medicoes = []
    with InfluxDBClient(
        url=INFLUXDB_URL, token=INFLUXDB_READ_TOKEN, org=INFLUXDB_ORG
    ) as client:
        tabelas = client.query_api().query(flux_query, org=INFLUXDB_ORG)
        for tabela in tabelas:
            for registro in tabela.records:
                ts = registro.get_time().astimezone(timezone.utc)
                vals = registro.values
                medicoes.append(
                    {
                        "timestamp": ts.strftime("%Y-%m-%dT%H:%M:%SZ"),
                        "sensor_id": vals.get("sensor_id", "estufa-01"),
                        "temperature": vals.get("temperature"),
                        "humidity": vals.get("humidity"),
                        "pressure": vals.get("pressure"),
                        "rssi": vals.get("rssi"),
                        "_dt": ts,
                    }
                )

    return medicoes


def extrair_timestamp_objeto(meta: dict, s3_key: str) -> Optional[datetime]:
    raw_captured = meta.get("captured-at") or meta.get("x-amz-meta-captured-at")
    if raw_captured:
        try:
            dt = datetime.fromisoformat(unquote(raw_captured).replace("Z", "+00:00"))
            return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
        except ValueError:
            pass

    # Fallback pelo prefixo YYYY-MM-DDTHH-MM-SS da chave S3
    prefixo = s3_key[:19]
    try:
        return datetime.strptime(prefixo, "%Y-%m-%dT%H-%M-%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def consultar_fotos_seaweed(inicio: datetime, fim: datetime) -> list[dict]:
    try:
        paginator = s3_reader_client.get_paginator("list_objects_v2")
        paginas = paginator.paginate(Bucket=SEAWEED_BUCKET)
    except ClientError as exc:
        codigo = exc.response.get("Error", {}).get("Code", "")
        if codigo == "NoSuchBucket":
            return []
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Erro ao listar objetos no SeaweedFS: {codigo}",
        )

    fotos = []
    for pagina in paginas:
        for obj in pagina.get("Contents", []):
            key = obj["Key"]
            try:
                head = s3_reader_client.head_object(Bucket=SEAWEED_BUCKET, Key=key)
            except ClientError:
                continue

            meta = {k.lower(): v for k, v in head.get("Metadata", {}).items()}
            dt_captura = extrair_timestamp_objeto(meta, key)
            if not dt_captura or not (inicio <= dt_captura <= fim):
                continue

            raw_yolo = unquote(meta.get("yolo-objects", "")).strip()
            if not raw_yolo or raw_yolo == "none":
                yolo_list = []
            else:
                yolo_list = [item.strip() for item in raw_yolo.split(",") if item.strip()]

            ocr_text = unquote(meta.get("ocr-text", "")).strip()

            fotos.append(
                {
                    "arquivo": key,
                    "captured_at": dt_captura.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "yolo_objects": yolo_list,
                    "ocr_text": ocr_text,
                    "imagem_url": f"/api/consulta/imagem/{key}",
                    "_dt": dt_captura,
                }
            )

    fotos.sort(key=lambda item: item["_dt"])
    return fotos


def parear_foto_com_medicao(dt_foto: datetime, medicoes: list[dict]) -> Optional[dict]:
    melhor_medicao = None
    menor_diferenca = float("inf")

    for med in medicoes:
        diff = abs((med["_dt"] - dt_foto).total_seconds())
        if diff <= TOLERANCIA_PAREAMENTO_SEGUNDOS and diff < menor_diferenca:
            menor_diferenca = diff
            melhor_medicao = med

    if not melhor_medicao:
        return None

    return {
        "timestamp": melhor_medicao["timestamp"],
        "sensor_id": melhor_medicao["sensor_id"],
        "temperature": melhor_medicao["temperature"],
        "humidity": melhor_medicao["humidity"],
        "pressure": melhor_medicao["pressure"],
        "rssi": melhor_medicao["rssi"],
        "diferenca_segundos": round(menor_diferenca, 1),
    }


@router.get("")
def consultar_dados_integrados(
    inicio: str = Query(..., description="Data/hora inicial ISO-8601 (ex: 2026-12-06T20:00:00Z)"),
    fim: str = Query(..., description="Data/hora final ISO-8601 (ex: 2026-12-06T22:00:00Z)"),
    _usuario: dict = Depends(require_authenticated_user),
):
    dt_inicio = parse_iso_utc(inicio, "inicio")
    dt_fim = parse_iso_utc(fim, "fim")

    if dt_fim < dt_inicio:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="O parâmetro 'fim' deve ser maior ou igual a 'inicio'.",
        )

    # Expande a busca do InfluxDB em ±5 min para parear fotos nas bordas do intervalo
    margem = timedelta(seconds=TOLERANCIA_PAREAMENTO_SEGUNDOS)
    medicoes_estendidas = consultar_medicoes_influx(dt_inicio - margem, dt_fim + margem)
    fotos_brutas = consultar_fotos_seaweed(dt_inicio, dt_fim)

    fotos_pareadas = []
    for foto in fotos_brutas:
        medicao_proxima = parear_foto_com_medicao(foto["_dt"], medicoes_estendidas)
        fotos_pareadas.append(
            {
                "arquivo": foto["arquivo"],
                "captured_at": foto["captured_at"],
                "yolo_objects": foto["yolo_objects"],
                "ocr_text": foto["ocr_text"],
                "imagem_url": foto["imagem_url"],
                "medicao_pareada": medicao_proxima,
            }
        )

    medicoes_no_intervalo = [
        {
            "timestamp": m["timestamp"],
            "sensor_id": m["sensor_id"],
            "temperature": m["temperature"],
            "humidity": m["humidity"],
            "pressure": m["pressure"],
            "rssi": m["rssi"],
        }
        for m in medicoes_estendidas
        if dt_inicio <= m["_dt"] <= dt_fim
    ]

    return {
        "periodo": {
            "inicio": dt_inicio.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "fim": dt_fim.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "tolerancia_pareamento_minutos": 5,
        },
        "resumo": {
            "total_fotos": len(fotos_pareadas),
            "total_medicoes": len(medicoes_no_intervalo),
        },
        "fotos": fotos_pareadas,
        "medicoes": medicoes_no_intervalo,
    }


@router.get("/imagem/{s3_key}")
def obter_imagem_seaweed(
    s3_key: str,
    token: Optional[str] = Query(None, description="Token JWT opcional via query string para tags <img>"),
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(security),
):
    """Retorna o JPEG armazenado no SeaweedFS usando apenas client_reader."""
    jwt_token = credentials.credentials if credentials else token
    if not jwt_token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token de autenticação não fornecido.",
        )
    validar_token_jwt(jwt_token)

    if Path(s3_key).name != s3_key:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Chave de arquivo inválida.")

    try:
        objeto = s3_reader_client.get_object(Bucket=SEAWEED_BUCKET, Key=s3_key)
    except ClientError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Imagem não encontrada.")

    return StreamingResponse(objeto["Body"], media_type="image/jpeg")


@router.delete("/fotos/{s3_key}")
def excluir_foto_seaweed(
    s3_key: str,
    _admin: dict = Depends(require_admin_user),
):
    """Remove uma foto do SeaweedFS (exclusivo para administradores)."""
    if Path(s3_key).name != s3_key:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Chave de arquivo inválida.",
        )

    try:
        s3_reader_client.head_object(Bucket=SEAWEED_BUCKET, Key=s3_key)
    except ClientError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Foto não encontrada no armazenamento.",
        )

    try:
        s3_writer_client.delete_object(Bucket=SEAWEED_BUCKET, Key=s3_key)
    except ClientError as exc:
        codigo = exc.response.get("Error", {}).get("Code", "ErroDesconhecido")
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Falha ao excluir objeto no SeaweedFS: {codigo}",
        )

    return {
        "mensagem": "Foto excluída com sucesso.",
        "arquivo": s3_key,
    }