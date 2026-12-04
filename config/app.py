import os


UPSTREAM_BASE_URL = os.getenv(
    "HOSPITAL_DIRECTORY_API_URL", "https://hospital-directory.onrender.com"
).rstrip("/")
