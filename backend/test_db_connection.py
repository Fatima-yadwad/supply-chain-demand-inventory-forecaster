
import os

from dotenv import load_dotenv
from sqlalchemy import create_engine, text

load_dotenv()

DATABASE_URL = os.getenv("DATABASE_URL")

if not DATABASE_URL:
    raise RuntimeError("DATABASE_URL is missing from .env")

engine = create_engine(
    DATABASE_URL,
    connect_args={"sslmode": "require"},
    pool_pre_ping=True,
)

try:
    with engine.connect() as connection:
        result = connection.execute(
            text("SELECT current_database(), current_user, version()")
        )
        database, user, version = result.fetchone()

        print("SUCCESS: Connected to Supabase!")
        print("Database:", database)
        print("User:", user)
        print("PostgreSQL:", version.split(",")[0])

except Exception as error:
    print("DATABASE CONNECTION FAILED")
    print(type(error).__name__, str(error))

finally:
    engine.dispose()
