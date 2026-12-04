FROM python:3.12.16-slim-bookworm
WORKDIR /srv
ENV PYTHONUNBUFFERED=1 FASTEMBED_CACHE_PATH=/models
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
# модель эмбеддингов скачивается при сборке, чтобы запуск не зависел от HF
RUN python -c "from fastembed import TextEmbedding; TextEmbedding('sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2', cache_dir='/models')"
COPY nimbus nimbus
COPY sql sql
COPY config config
COPY prompts prompts
COPY data data
COPY eval eval
COPY tests tests
COPY tools tools
COPY pytest.ini .
ARG GIT_COMMIT=unknown
ENV GIT_COMMIT=${GIT_COMMIT}
