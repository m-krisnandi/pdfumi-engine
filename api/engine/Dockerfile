# syntax=docker/dockerfile:1
# The same programs and Python packages as on the PDFumi server
FROM ubuntu:22.04
WORKDIR /app/engine
RUN apt-get update \
	&& DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
		curl \
		imagemagick \
		libheif1 \
		ocrmypdf \
		tesseract-ocr \
		tesseract-ocr-eng \
		tesseract-ocr-ind \
		tesseract-ocr-jpn \
		fonts-liberation \
		fonts-dejavu-core \
		fonts-crosextra-carlito \
		fonts-crosextra-caladea \
		fonts-opensymbol \
		fonts-symbola \
		fonts-noto-core \
		fonts-noto-cjk \
		ghostscript \
		qpdf \
		poppler-utils \
		python3 \
		python3-pip \
		python3-venv \
	&& rm -rf /var/lib/apt/lists/* \
	&& useradd -ms /bin/bash pdfumi

COPY . /app/engine
RUN python3 -m venv /app/engine-env \
	&& /app/engine-env/bin/pip install --no-cache-dir --upgrade pip \
	&& /app/engine-env/bin/pip install --no-cache-dir -r requirements.txt
ENV PATH=/app/engine-env/bin:$PATH
USER pdfumi
