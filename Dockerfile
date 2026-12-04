FROM python:3.13.18-alpine3.24
COPY jellyfin_scim.py /app/jellyfin_scim.py
USER 65534:65534
EXPOSE 8080
ENTRYPOINT ["python", "-I", "-u", "/app/jellyfin_scim.py"]
