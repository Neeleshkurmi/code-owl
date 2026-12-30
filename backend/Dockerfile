FROM python:3.12-slim
WORKDIR /srv
RUN useradd --create-home codeowl
COPY requirements.txt requirements-worker.txt ./
RUN pip install --no-cache-dir -r requirements-worker.txt
# The CPU embedding model that ChromaDB would otherwise download during a review.
ADD --checksum=sha256:913d7300ceae3b2dbc2c50d1de4baacab4be7b9380491c27fab7418616a16ec3 \
    https://chroma-onnx-models.s3.amazonaws.com/all-MiniLM-L6-v2/onnx.tar.gz /tmp/onnx.tar.gz
RUN dir=/home/codeowl/.cache/chroma/onnx_models/all-MiniLM-L6-v2 \
    && mkdir -p $dir && tar -xzf /tmp/onnx.tar.gz -C $dir && chown -R codeowl /home/codeowl/.cache
COPY alembic.ini ./
COPY alembic alembic
COPY app app
COPY worker worker
COPY eval eval
USER codeowl
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
