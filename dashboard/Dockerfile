FROM python:3.12-slim
WORKDIR /app
COPY assistant/requirements.txt assistant/requirements.txt
COPY dashboard/requirements.txt dashboard/requirements.txt
RUN pip install --no-cache-dir -r dashboard/requirements.txt
COPY assistant/*.py assistant/
COPY dashboard/*.py dashboard/
COPY .streamlit/config.toml .streamlit/config.toml
RUN useradd --system --create-home streamlit
USER streamlit
CMD ["sh", "-c", "exec python -m streamlit run dashboard/app.py --server.address=0.0.0.0 --server.port=${PORT:-8080}"]
