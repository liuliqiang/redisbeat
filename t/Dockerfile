# Image for running the unit tests; see t/docker-compose.yml.
#
# Only the dependencies are baked in. The repository is bind-mounted at
# /src at run time, so code edits don't need a rebuild.
ARG PYTHON_VERSION=3.11
FROM python:${PYTHON_VERSION}-slim

COPY t/requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir --root-user-action=ignore -r /tmp/requirements.txt

WORKDIR /src
