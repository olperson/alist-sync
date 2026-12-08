FROM python:3.10-alpine AS dependencies
WORKDIR /build
COPY requirements.txt .
RUN apk add --no-cache gcc musl-dev \
    && pip install --no-cache-dir --prefix=/install -r requirements.txt

FROM python:3.10-alpine
LABEL org.opencontainers.image.source="https://github.com/olperson/alist-sync"
RUN apk add --no-cache tzdata
WORKDIR /app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
COPY --from=dependencies /install/ /usr/local/
COPY alist-sync-web.py alist_sync.py VERSION LICENSE ./
COPY static ./static
COPY templates ./templates
EXPOSE 52441
CMD ["python", "alist-sync-web.py"]
