ARG BUILD_FROM=python:3.12-alpine
FROM ${BUILD_FROM}

COPY requirements.txt /

# paho-mqtt==1.6.1 es Python puro: no requiere gcc, musl-dev ni python3-dev
RUN pip3 install --no-cache-dir -r /requirements.txt

COPY run.sh /
COPY ondyne_worker.py /

RUN chmod +x /run.sh /ondyne_worker.py

CMD [ "/run.sh" ]
