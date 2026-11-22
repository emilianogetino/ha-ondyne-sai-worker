ARG BUILD_FROM
FROM ${BUILD_FROM}

COPY requirements.txt /

RUN apk add --no-cache gcc musl-dev python3-dev && \
    pip3 install --no-cache-dir -r /requirements.txt

COPY run.sh /
COPY ondyne_worker.py /

RUN chmod +x /run.sh /ondyne_worker.py

CMD [ "/run.sh" ]
