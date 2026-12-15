FROM docker.io/library/python:3.13-alpine
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY ac_optimizer/defrost.py /app/ac_optimizer/defrost.py
COPY ac_optimizer/appdaemon_app/room_regulator.py /app/ac_optimizer/appdaemon_app/room_regulator.py
COPY server.py preview.py control.py /app/
USER 65534:65534
CMD ["python3", "/app/server.py"]
