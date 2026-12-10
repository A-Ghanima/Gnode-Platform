FROM python:3.12-alpine
RUN apk add --no-cache docker-cli docker-cli-compose tzdata
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 DOCKER_CONFIG=/tmp/.docker
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY *.py ./
CMD ["python", "-u", "tracker.py"]
