FROM python:3.12-slim

WORKDIR /app

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    DEFAULT_IMAGES_DIR=/data/pictures \
    DEFAULT_OUTPUT_DIR=/data/output \
    DEFAULT_SELECTED_DIR=/data/selected \
    DEFAULT_DIFF_A=/data/diff_a \
    DEFAULT_DIFF_B=/data/diff_b \
    DEFAULT_DIFF_OUT=/data/diff_c \
    PORT=8765

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py .
COPY templates ./templates

EXPOSE 8765

CMD ["python", "app.py"]
