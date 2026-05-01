FROM mcr.microsoft.com/azure-functions/python:4-python3.11
RUN apt-get update && apt-get install -y --no-install-recommends gcc libpq-dev && rm -rf /var/lib/apt/lists/*
WORKDIR /home/site/wwwroot
COPY pyproject.toml .
COPY bookbot_core ./bookbot_core
COPY bookbot_ingestion ./bookbot_ingestion
RUN pip install --no-cache-dir -e "."
# Direct the Functions runtime to the package subdirectory where host.json
# and function subfolders live. The Dockerfile copies bookbot_ingestion/ as a
# subdirectory of wwwroot (required for pip -e install), so discovery must
# start from that subdirectory rather than wwwroot root.
ENV AzureWebJobsScriptRoot=/home/site/wwwroot/bookbot_ingestion \
    AzureFunctionsJobHost__Logging__Console__IsEnabled=true
