FROM public.ecr.aws/lambda/python:3.12-arm64

ENV HOME=/var/task \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

COPY query/requirements.txt /tmp/query-requirements.txt
RUN pip install --no-cache-dir -r /tmp/query-requirements.txt \
    && python -c "import duckdb; connection = duckdb.connect(); connection.execute('INSTALL httpfs'); connection.execute('LOAD httpfs'); connection.close()" \
    && mkdir -p /tmp/.duckdb \
    && cp -a /var/task/.duckdb/extensions /tmp/.duckdb/extensions \
    && test -n "$(find /tmp/.duckdb/extensions -name httpfs.duckdb_extension -print -quit)"

COPY shared/ ${LAMBDA_TASK_ROOT}/shared/
COPY query/ ${LAMBDA_TASK_ROOT}/query/

ENV HOME=/tmp \
    DUCKDB_EXTENSION_DIRECTORY=/tmp/.duckdb/extensions
CMD ["query.handler.lambda_handler"]
