FROM python:3.12-alpine
RUN apk add --no-cache iproute2 iputils openssl openssh-client
COPY host.py /opt/nssa/host.py
RUN mkdir -p /opt/nssa/tls && openssl req -x509 -newkey rsa:2048 -nodes -keyout /opt/nssa/tls/key.pem -out /opt/nssa/tls/cert.pem -days 3650 -subj '/CN=nssa-lms.local'
CMD ["python", "/opt/nssa/host.py"]
