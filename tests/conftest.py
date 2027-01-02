import os

# Do not inherit DATABASE_URL; imports must bind only to an isolated test DB.
os.environ["DATABASE_URL"] = "sqlite:///:memory:"
os.environ["VERVFY_HTTPS_ONLY"] = "1"
