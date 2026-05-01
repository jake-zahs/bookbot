FROM mcr.microsoft.com/azure-functions/python:4-python3.11
WORKDIR /home/site/wwwroot
COPY pyproject.toml .
COPY bookbot_core ./bookbot_core
COPY bookbot_qbo ./bookbot_qbo
RUN pip install --no-cache-dir -e "."
