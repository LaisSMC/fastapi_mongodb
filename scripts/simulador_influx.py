import argparse
import math
import os
import random
from datetime import datetime, timedelta, timezone
from pathlib import Path

from dotenv import load_dotenv
from influxdb_client import InfluxDBClient, Point, WritePrecision
from influxdb_client.client.write_api import SYNCHRONOUS
from PIL import ExifTags, Image

ROOT_DIR = Path(__file__).resolve().parent.parent
load_dotenv(ROOT_DIR / ".env")

INFLUXDB_URL = os.getenv("INFLUXDB_HOST_URL", "http://localhost:8086")
INFLUXDB_ORG = os.getenv("INFLUXDB_ORG", "agro")
INFLUXDB_BUCKET = os.getenv("INFLUXDB_BUCKET", "horticultura")
INFLUXDB_WRITE_TOKEN = os.getenv("INFLUXDB_WRITE_TOKEN")


def parse_iso_utc(dt_str: str) -> datetime:
    dt = datetime.fromisoformat(dt_str.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def arredondar_10_minutos(dt: datetime) -> datetime:
    minuto_alinhado = (dt.minute // 10) * 10
    return dt.replace(minute=minuto_alinhado, second=0, microsecond=0)


def extrair_intervalo_das_fotos(pasta: Path) -> tuple[datetime, datetime]:
    """Lê o DateTimeOriginal do EXIF de todos os JPEGs da pasta e define a janela."""
    timestamps = []
    for arquivo in pasta.iterdir():
        if arquivo.suffix.lower() not in {".jpg", ".jpeg"}:
            continue
        try:
            with Image.open(arquivo) as img:
                exif = img.getexif()
                if not exif:
                    continue
                # Tag 36867 = DateTimeOriginal, Tag 306 = DateTime
                raw_dt = exif.get(36867) or exif.get(306)
                if raw_dt:
                    # Formato EXIF padrão: "YYYY:MM:DD HH:MM:SS"
                    dt = datetime.strptime(str(raw_dt), "%Y:%m:%d %H:%M:%S").replace(
                        tzinfo=timezone.utc
                    )
                    timestamps.append(dt)
        except Exception as exc:
            print(f"Aviso: não foi possível ler EXIF de {arquivo.name}: {exc}")

    if not timestamps:
        raise ValueError(
            f"Nenhuma foto JPEG com metadado EXIF DateTimeOriginal encontrada em '{pasta}'."
        )

    inicio = min(timestamps) - timedelta(hours=1)
    fim = max(timestamps) + timedelta(hours=1)
    print(
        f"EXIF detectado em {len(timestamps)} foto(s). "
        f"Janela ajustada: {inicio.isoformat()} até {fim.isoformat()}"
    )
    return inicio, fim


def gerar_leitura_realista(ts: datetime) -> dict:
    hora_decimal = ts.hour + ts.minute / 60.0
    ciclo_solar = math.sin((hora_decimal - 8.0) * math.pi / 12.0)

    temperature = round(24.0 + 5.5 * ciclo_solar + random.uniform(-0.6, 0.6), 2)
    humidity = round(max(35.0, min(95.0, 68.0 - 14.0 * ciclo_solar + random.uniform(-2.0, 2.0))), 2)
    pressure = round(1013.2 + random.uniform(-2.5, 2.5), 2)
    rssi = random.randint(-78, -52)

    return {
        "temperature": temperature,
        "humidity": humidity,
        "pressure": pressure,
        "rssi": rssi,
    }


def popular_influx(inicio: datetime, fim: datetime, sensor_id: str = "estufa-01") -> None:
    if not INFLUXDB_WRITE_TOKEN:
        raise RuntimeError("INFLUXDB_WRITE_TOKEN não encontrado no .env.")

    atual = arredondar_10_minutos(inicio)
    fim_alinhado = arredondar_10_minutos(fim)

    pontos = []
    while atual <= fim_alinhado:
        dados = gerar_leitura_realista(atual)
        ponto = (
            Point("measurements")
            .tag("sensor_id", sensor_id)
            .field("temperature", dados["temperature"])
            .field("humidity", dados["humidity"])
            .field("pressure", dados["pressure"])
            .field("rssi", dados["rssi"])
            .time(atual, WritePrecision.S)
        )
        pontos.append(ponto)
        atual += timedelta(minutes=10)

    if not pontos:
        print("Nenhum ponto gerado para o intervalo informado.")
        return

    print(f"Conectando em {INFLUXDB_URL} (org={INFLUXDB_ORG}, bucket={INFLUXDB_BUCKET})...")
    with InfluxDBClient(url=INFLUXDB_URL, token=INFLUXDB_WRITE_TOKEN, org=INFLUXDB_ORG) as client:
        write_api = client.write_api(write_options=SYNCHRONOUS)
        # Envia em lotes de 500 pontos para suportar janelas longas rapidamente
        for i in range(0, len(pontos), 500):
            write_api.write(bucket=INFLUXDB_BUCKET, org=INFLUXDB_ORG, record=pontos[i : i + 500])

    print(
        f"Sucesso! {len(pontos)} medições gravadas de "
        f"{pontos[0]._time.isoformat()} até {pontos[-1]._time.isoformat()}."
    )


if __name__ == "__main__":
    agora = datetime.now(timezone.utc)
    parser = argparse.ArgumentParser(
        description="Simulador de séries temporais (10 em 10 min) para o bucket horticultura."
    )
    parser.add_argument(
        "--pasta-fotos",
        type=Path,
        help="Pasta contendo as fotos JPEG reais para sincronizar o intervalo automaticamente pelo EXIF.",
    )
    parser.add_argument(
        "--inicio",
        default=(agora - timedelta(days=3)).isoformat(),
        help="Data/hora inicial em ISO-8601 (ex: 2026-12-05T00:00:00Z).",
    )
    parser.add_argument(
        "--fim",
        default=(agora + timedelta(hours=1)).isoformat(),
        help="Data/hora final em ISO-8601 (ex: 2026-12-08T23:59:00Z).",
    )
    args = parser.parse_args()

    if args.pasta_fotos:
        dt_inicio, dt_fim = extrair_intervalo_das_fotos(args.pasta_fotos)
    else:
        dt_inicio = parse_iso_utc(args.inicio)
        dt_fim = parse_iso_utc(args.fim)

    popular_influx(dt_inicio, dt_fim)