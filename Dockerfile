FROM python:3.11-slim

# إعداد متغيرات البيئة لبايثون
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DOWNLOAD_DIR=/tmp/downloads \
    DOWNLOAD_TIMEOUT=180

# تثبيت ffmpeg و nodejs (ضروري لدمج الصوت والفيديو واستخراج MP3 وتشغيل محركات yt-dlp)
RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    nodejs \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# نسخ وتثبيت الاعتماديات مع تحديث yt-dlp لأحدث إصدار عند البناء
COPY requirements.txt .
RUN pip install --no-cache-dir --upgrade pip && \
    pip install --no-cache-dir --upgrade -r requirements.txt

# نسخ بقية ملفات المشروع
COPY . .

# إنشاء مجلد التحميلات المؤقت
RUN mkdir -p /tmp/downloads

EXPOSE 5000

# تشغيل الخادم عبر Gunicorn مع الاستماع على المنفذ المحدد من Render
CMD ["sh", "-c", "gunicorn app:app --bind 0.0.0.0:${PORT:-5000} --workers 2 --threads 4 --timeout 300"]
