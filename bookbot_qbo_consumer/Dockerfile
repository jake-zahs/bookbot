FROM mcr.microsoft.com/azure-functions/python:4-python3.11
RUN apt-get update && apt-get install -y --no-install-recommends gcc libpq-dev && rm -rf /var/lib/apt/lists/*
WORKDIR /home/site/wwwroot
COPY pyproject.toml .
COPY bookbot_core ./bookbot_core
COPY bookbot_qbo ./bookbot_qbo
COPY bookbot_qbo_consumer ./bookbot_qbo_consumer
RUN pip install --no-cache-dir -e "."
ENV AzureWebJobsScriptRoot=/home/site/wwwroot/bookbot_qbo_consumer \
    AzureFunctionsJobHost__Logging__Console__IsEnabled=true
