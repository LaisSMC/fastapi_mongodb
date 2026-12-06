import argparse
import math
import os
import random
from datetime import datetime, timedelta, timezone
from pathlib import Path

from dotenv import load_dotenv
from influxdb_client import InfluxDBClient, Point, WritePrecision
from influxdb_client.client.write_api import SYNCHRONOUS

# Carrega o .env da raiz do projeto
ROOT_DIR = Path(__file__).resolve().parent.parent
load_dotenv(ROOT_DIR / ".env")

# Como o script roda no host (fora do Docker), usa localhost:8086 por padrão
INFLUXDB_URL = os.getenv("INFLUXDB_HOST_URL", "http://localhost:8086")
INFLUXDB_ORG = os.getenv("INFLUXDB_ORG", "agro")
INFLUXDB_BUCKET = os.getenv("INFLUXDB_BUCKET", "horticultura")
INFLUXDB_WRITE_TOKEN = os.getenv("INFLUXDB_WRITE_TOKEN")


def parse_iso_utc(dt_str: str) -> datetime:
    """Converte string ISO-8601 para datetime com timezone UTC."""
    dt = datetime.fromisoformat(dt_str.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def arredondar_10_minutos(dt: datetime) -> datetime:
    """Alinha o timestamp para múltiplos exatos de 10 minutos (00, 10, 20, 30, 40, 50)."""
    minuto_alinhado = (dt.minute // 10) * 10
    return dt.replace(minute=minuto_alinhado, second=0, microsecond=0)


def gerar_leitura_realista(ts: datetime) -> dict:
    """Gera valores coerentes com o ciclo diário de uma estufa agrícola."""
    hora_decimal = ts.hour + ts.minute / 60.0
    # Pico térmico por volta das 14h UTC (11h BRT) e mínima na madrugada
    ciclo_solar = math.sin((hora_decimal - 8.0) * math.pi / 12.0)

    temperature = round(24.0 + 5.5 * ciclo_solar + random.uniform(-0.6, 0.6), 2)
    # Umidade inversamente proporcional à temperatura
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
        raise RuntimeError(
            "INFLUXDB_WRITE_TOKEN não encontrado no .env. "
            "Verifique se o arquivo .env está preenchido na raiz do repositório."
        )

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
        write_api.write(bucket=INFLUXDB_BUCKET, org=INFLUXDB_ORG, record=pontos)

    print(
        f"Sucesso! {len(pontos)} medições gravadas de "
        f"{pontos[0]._time.isoformat()} até {pontos[-1]._time.isoformat()}."
    )


if __name__ == "__main__":
    agora = datetime.now(timezone.utc)
    padrao_inicio = (agora - timedelta(days=3)).isoformat()
    padrao_fim = (agora + timedelta(hours=1)).isoformat()

    parser = argparse.ArgumentParser(
        description="Simulador de séries temporais (10 em 10 min) para o bucket horticultura."
    )
    parser.add_argument(
        "--inicio",
        default=padrao_inicio,
        help="Data/hora inicial em ISO-8601 (ex: 2026-12-05T00:00:00Z). Padrão: 3 dias atrás.",
    )
    parser.add_argument(
        "--fim",
        default=padrao_fim,
        help="Data/hora final em ISO-8601 (ex: 2026-12-08T23:59:00Z). Padrão: agora + 1h.",
    )
    args = parser.parse_args()

    popular_influx(parse_iso_utc(args.inicio), parse_iso_utc(args.fim))