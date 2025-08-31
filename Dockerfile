# Koristimo Python 3.11
FROM python:3.11-slim

# Postavi radni direktorij
WORKDIR /app

# Kopiraj requirements
COPY requirements.txt .

# Instaliraj dependencies
RUN pip install --no-cache-dir -r requirements.txt

# Kopiraj ostatak aplikacije
COPY . .

# Kopiraj wait-for-it.sh i napravi ga izvršnim
COPY wait-for-it.sh .
RUN ["chmod", "+x", "./wait-for-it.sh"]

# Pokreni aplikaciju tek kad baze budu dostupne
CMD ["./wait-for-it.sh", "mysql:3306", "--", "./wait-for-it.sh", "redis:6379", "--", "uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8000"]
