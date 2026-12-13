FROM python:3.11-slim
WORKDIR /srv/sales
COPY requirements.txt .
RUN pip install --disable-pip-version-check --no-cache-dir -r requirements.txt
COPY *.py schema.sql ./
COPY templates templates
COPY static static
RUN test -s static/ui/index.html && useradd --create-home sales
USER sales
CMD ["python","app.py"]
