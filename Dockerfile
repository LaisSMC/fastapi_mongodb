FROM python:3.11-slim

WORKDIR /app

# Instala Tesseract OCR (com idioma português) e dependências gráficas do OpenCV/YOLOv8
RUN apt-get update && apt-get install -y --no-install-recommends \
    tesseract-ocr \
    tesseract-ocr-por \
    libgl1 \
    libglib2.0-0 \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .

# Instala PyTorch leve (apenas CPU) antes para evitar baixar +2GB de pacotes de placa de vídeo (CUDA)
RUN pip install --no-cache-dir torch torchvision --index-url https://download.pytorch.org/whl/cpu \
    && pip install --no-cache-dir -r requirements.txt

COPY ./app ./app

EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--reload"]