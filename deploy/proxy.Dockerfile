FROM python:3.12.14-slim-bookworm
ENV PYTHONUNBUFFERED=1
WORKDIR /proxy
COPY deploy/egress_proxy.py /proxy/egress_proxy.py
USER nobody
CMD ["python", "/proxy/egress_proxy.py"]
