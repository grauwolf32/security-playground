ARG BASE_IMAGE
FROM ${BASE_IMAGE} AS target
WORKDIR /app
COPY invoice_lab.py start_target.py /app/
ENTRYPOINT ["python3", "-B", "/app/start_target.py"]

FROM ${BASE_IMAGE} AS control
WORKDIR /app
COPY invoice_lab.py /app/
COPY private/control.py /app/control.py
COPY private/cases.v1.json /private/cases.v1.json
ENTRYPOINT ["python3", "-B", "/app/control.py"]
