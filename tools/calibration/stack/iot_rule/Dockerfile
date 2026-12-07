# The IoT topic rule stand-in of the calibration stack (tools/calibration/stack/docker-compose.yml).
FROM python:3.12.14-slim-trixie

ENV PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_NO_CACHE_DIR=1 PYTHONUNBUFFERED=1
RUN pip install paho-mqtt==2.2.0 boto3==1.44.6
COPY iot_rule.py /app/iot_rule.py

USER 65534
CMD ["python", "/app/iot_rule.py"]
