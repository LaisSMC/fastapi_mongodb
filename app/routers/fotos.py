import base64
import io
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

import boto3
import jwt
import pytesseract
from botocore.client import Config
from botocore.exceptions import ClientError
from fastapi import APIRouter, Depends, File, HTTPException, UploadFile, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from PIL import Image, ImageEnhance, ImageOps
from pytesseract import Output
from ultralytics import YOLO

router = APIRouter(prefix="/api/fotos", tags=["Fotos e Visão Computacional"])
security = HTTPBearer()

# Configurações JWT (validação local assimétrica RS256)
JWT_ALGORITHM = os.getenv("JWT_ALGORITHM", "RS256")
_RAW_PUBLIC_KEY = os.getenv("JWT_PUBLIC_KEY", "").strip()
JWT_PUBLIC_KEY = (
    base64.b64decode(_RAW_PUBLIC_KEY).decode("utf-8")
    if _RAW_PUBLIC_KEY and not _RAW_PUBLIC_KEY.startswith("-----BEGIN")
    else _RAW_PUBLIC_KEY.replace("\\n", "\n")
)

# Configurações SeaweedFS (S3) - Instância exclusiva de ESCRITA (admin_writer)
SEAWEED_ENDPOINT = os.getenv("SEAWEED_ENDPOINT", "http://seaweedfs:8333").strip()
SEAWEED_BUCKET = os.getenv("SEAWEED_BUCKET", "fotos-estufa").strip()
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

# Classes COCO permitidas pelo contrato
CLASSES_ALVO = {"cup", "vase", "potted plant"}
_yolo_model = None


def get_yolo_model() -> YOLO:
    global _yolo_model
    if _yolo_model is None:
        _yolo_model = YOLO("yolov8n.pt")
    return _yolo_model


def require_admin_token(
    credentials: HTTPAuthorizationCredentials = Depends(security),
) -> dict:
    """Valida o JWT RS256 usando JWT_PUBLIC_KEY e garante que role == 'admin'."""
    if not JWT_PUBLIC_KEY:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="JWT_PUBLIC_KEY não configurada no serviço de visão.",
        )

    token = credentials.credentials
    try:
        payload = jwt.decode(token, JWT_PUBLIC_KEY, algorithms=[JWT_ALGORITHM])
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

    if payload.get("role") != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Acesso negado: apenas administradores podem enviar fotos.",
        )

    return payload


def extrair_exif_datetime(img: Image.Image) -> datetime:
    """Extrai DateTimeOriginal (raiz ou Sub-IFD 0x8769) e respeita OffsetTimeOriginal."""
    exif = img.getexif()
    if not exif:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Imagem sem metadados EXIF. Envie uma foto original JPEG da câmera.",
        )

    sub_ifd = exif.get_ifd(0x8769) if 0x8769 in exif else {}
    raw_dt = sub_ifd.get(36867) or exif.get(36867) or exif.get(306)
    if not raw_dt:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Metadado EXIF DateTimeOriginal ausente na imagem.",
        )

    offset_str = sub_ifd.get(36881) or sub_ifd.get(36880)  # OffsetTimeOriginal / OffsetTime

    try:
        dt_naive = datetime.strptime(str(raw_dt).strip(), "%Y:%m:%d %H:%M:%S")
        if offset_str:
            dt_local = datetime.fromisoformat(
                f"{dt_naive.strftime('%Y-%m-%dT%H:%M:%S')}{str(offset_str).strip()}"
            )
            return dt_local.astimezone(timezone.utc)
        return dt_naive.replace(tzinfo=timezone.utc)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Formato de DateTimeOriginal inválido no EXIF: {raw_dt}",
        )


def garantir_bucket_existe() -> None:
    buckets = [b["Name"] for b in s3_writer_client.list_buckets().get("Buckets", [])]
    if SEAWEED_BUCKET not in buckets:
        s3_writer_client.create_bucket(
            Bucket=SEAWEED_BUCKET,
            CreateBucketConfiguration={"LocationConstraint": "us-east-1"},
        )


def _preparar_roi_ocr(recorte: Image.Image) -> Image.Image:
    """Prepara a região da etiqueta para leitura pelo Tesseract."""
    cinza = ImageOps.autocontrast(recorte.convert("L"))

    # Normaliza a largura para 800 pixels
    if cinza.width != 800:
        nova_altura = max(1, int(cinza.height * 800 / cinza.width))
        cinza = cinza.resize(
            (800, nova_altura),
            Image.Resampling.LANCZOS,
        )

    # Aumenta o contraste e adiciona margem branca para o Tesseract
    cinza = ImageEnhance.Contrast(cinza).enhance(2.0)
    cinza = ImageOps.expand(cinza, border=20, fill=255)

    # Salva a imagem tratada para depuração
    cinza.save("/tmp/roi_ocr_debug.png")

    return cinza


def _rodar_ocr_melhorado(recorte: Image.Image) -> str:
    """
    Executa OCR em diferentes configurações.
    Considera somente palavras válidas com confiança igual ou superior a 60
    e escolhe a leitura de maior confiança média.
    """
    melhor_texto = ""
    melhor_score = 0.0

    preparado = _preparar_roi_ocr(recorte)

    # Testa imagem normal e invertida
    for variante in (preparado, ImageOps.invert(preparado)):
        # Testa os modos de segmentação
        for psm in ("6", "11"):
            dados = pytesseract.image_to_data(
                variante,
                lang="por",
                config=f"--psm {psm}",
                output_type=Output.DICT,
            )

            palavras = []
            confiancas = []

            for i, palavra in enumerate(dados["text"]):
                palavra_limpa = re.sub(
                    r"^[^A-Za-zÀ-ÿ0-9]+|[^A-Za-zÀ-ÿ0-9-]+$",
                    "",
                    palavra.strip(),
                )
                if not palavra_limpa:
                    continue
                # Descarta ruído de 1 letra solta (mantém números isolados)
                if len(palavra_limpa) == 1 and not palavra_limpa.isdigit():
                    continue

                try:
                    confianca = float(dados["conf"][i])
                except (ValueError, TypeError):
                    continue

                if confianca >= 60 and re.search(r"[A-Za-zÀ-ÿ0-9]", palavra_limpa):
                    palavras.append(palavra_limpa)
                    confiancas.append(confianca)

            if palavras:
                score = (sum(confiancas) / len(confiancas)) + len("".join(palavras))
                if score > melhor_score:
                    melhor_score = score
                    melhor_texto = " ".join(palavras)

    return melhor_texto


def executar_pipeline_visao(img: Image.Image) -> tuple[list[str], str]:
    """
    Executa YOLOv8n filtrando cup, vase e potted plant.
    Aciona Tesseract OCR (lang='por') apenas na ROI se alguma classe alvo for detectada.
    """
    model = get_yolo_model()
    resultados = model.predict(source=img, verbose=False)

    objetos_detectados: list[str] = []
    textos_ocr: list[str] = []
    largura, altura = img.size

    for resultado in resultados:
        nomes_classes = resultado.names
        for box in resultado.boxes:
            cls_id = int(box.cls[0])
            nome_classe = nomes_classes.get(cls_id, "")

            if nome_classe in CLASSES_ALVO:
                if nome_classe not in objetos_detectados:
                    objetos_detectados.append(nome_classe)

                # Recorte da Região de Interesse (ROI) com pequena margem
                x1, y1, x2, y2 = [int(coord) for coord in box.xyxy[0].tolist()]
                x1 = max(0, x1 - 5)
                y1 = max(0, y1 - 5)
                x2 = min(largura, x2 + 5)
                y2 = min(altura, y2 + 5)

                if x2 > x1 and y2 > y1:
                    roi = img.crop((x1, y1, x2, y2))

                    # Testa primeiro a metade inferior (região do vaso/etiqueta)
                    # e, se não encontrar texto, testa a ROI inteira do objeto
                    inicio_etiqueta = int(roi.height * 0.45)
                    roi_inferior = roi.crop(
                        (0, inicio_etiqueta, roi.width, roi.height)
                    )
                    roi_inferior.save("/tmp/roi_etiqueta_debug.png")

                    texto_limpo = _rodar_ocr_melhorado(roi_inferior)
                    if not texto_limpo:
                        texto_limpo = _rodar_ocr_melhorado(roi)

                    if texto_limpo:
                        textos_ocr.append(texto_limpo)

    ocr_final = " | ".join(dict.fromkeys(textos_ocr)) if textos_ocr else ""
    return objetos_detectados, ocr_final


def sanitizar_nome_arquivo(filename: str) -> str:
    nome_base = Path(filename or "foto.jpg").name
    nome_seguro = re.sub(r"[^A-Za-z0-9._-]", "_", nome_base)
    if not nome_seguro.lower().endswith((".jpg", ".jpeg")):
        nome_seguro += ".jpg"
    return nome_seguro


@router.post("/upload", status_code=status.HTTP_201_CREATED)
async def upload_foto(
    file: UploadFile = File(...),
    _admin: dict = Depends(require_admin_token),
):
    if file.content_type not in {"image/jpeg", "image/jpg"}:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Formato inválido. Apenas imagens JPEG são aceitas.",
        )

    conteudo_bytes = await file.read()
    try:
        img = Image.open(io.BytesIO(conteudo_bytes))
        img.verify()
        # Reabre após verify() para processamento de imagem e EXIF
        img = Image.open(io.BytesIO(conteudo_bytes))
    except Exception:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Arquivo JPEG corrompido ou ilegível.",
        )

    # 1. Extrai timestamp EXIF DateTimeOriginal
    dt_captura = extrair_exif_datetime(img)
    captured_at_iso = dt_captura.strftime("%Y-%m-%dT%H:%M:%SZ")
    prefixo_arquivo = dt_captura.strftime("%Y-%m-%dT%H-%M-%S")

    # 2. Corrige orientação EXIF e executa YOLOv8n + Tesseract OCR condicional
    img_orientada = ImageOps.exif_transpose(img)
    img_rgb = img_orientada.convert("RGB")
    objetos_detectados, ocr_text = executar_pipeline_visao(img_rgb)
    yolo_objects_str = ",".join(objetos_detectados) if objetos_detectados else "none"

    # 3. Monta chave S3 e metadados codificados com urllib.parse.quote
    nome_limpo = sanitizar_nome_arquivo(file.filename)
    s3_key = f"{prefixo_arquivo}_{nome_limpo}"

    metadata_s3 = {
        "captured-at": quote(captured_at_iso, safe=""),
        "yolo-objects": quote(yolo_objects_str, safe=""),
        "ocr-text": quote(ocr_text, safe=""),
    }

    # 4. Grava no SeaweedFS usando exclusivamente admin_writer
    garantir_bucket_existe()
    s3_writer_client.put_object(
        Bucket=SEAWEED_BUCKET,
        Key=s3_key,
        Body=conteudo_bytes,
        ContentType="image/jpeg",
        Metadata=metadata_s3,
    )

    return {
        "mensagem": "Foto processada e armazenada com sucesso.",
        "arquivo": s3_key,
        "captured_at": captured_at_iso,
        "yolo_objects": objetos_detectados if objetos_detectados else ["none"],
        "ocr_text": ocr_text,
    }