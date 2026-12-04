import os
from dotenv import load_dotenv
import logging
from typing import Optional, List
from urllib.parse import urlparse

logging.basicConfig(
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    level=logging.INFO
)
logger = logging.getLogger(__name__)


def _redact_url(url: Optional[str]) -> Optional[str]:
    """Zwraca URL bez userinfo (user:password@), bezpieczny do logowania."""
    if not url:
        return url
    parsed = urlparse(url)
    netloc = parsed.hostname or ""
    if parsed.port:
        netloc += f":{parsed.port}"
    return parsed._replace(netloc=netloc).geturl()

class Config:
    """Klasa konfiguracyjna dla telegram.pump.bot"""
    
    def __init__(self):
        # Załaduj zmienne środowiskowe z pliku .env
        dotenv_path = os.path.join(os.path.dirname(__file__), '..', '.env')
        if os.path.exists(dotenv_path):
            load_dotenv(dotenv_path)
            logger.info(f"Załadowano zmienne środowiskowe z: {dotenv_path}")
        else:
            logger.warning(f"Nie znaleziono pliku .env w {dotenv_path}, korzystanie ze zmiennych systemowych.")
        
        # Telethon konfiguracja
        self.telethon_bot_name = os.getenv("TELETHON_BOT_NAME")
        self.telethon_bot_token = os.getenv("TELETHON_BOT_TOKEN")
        self.telethon_api_phone = os.getenv("TELETHON_API_PHONE")
        self.telethon_api_id = os.getenv("TELETHON_API_ID")
        self.telethon_api_hash = os.getenv("TELETHON_API_HASH")
        self.telethon_user_id = os.getenv("TELETHON_USER_ID")
        self.telethon_bot_id = os.getenv("TELETHON_BOT_ID")
        
        # Telethon Controller - dodatkowa konfiguracja
        # TELEGRAM_SESSION_NAME: Nazwa sesji Telethon (plik .session)
        # Domyślnie: "pump_bot_session" - używane do przechowywania stanu sesji klienta
        self.telegram_session_name = os.getenv("TELEGRAM_SESSION_NAME", "pump_bot_session")
        
        # TELEGRAM_ADMIN_USERS: Lista ID użytkowników z uprawnieniami administratorskimi
        # Format: "123456789,987654321,555666777" (oddzielone przecinkami)
        # Opcjonalne - jeśli nie ustawione, brak administratorów będzie dostępnych
        # Usunięto system admin users
        
        # ENABLE_ERROR_RESPONSES: Czy bot powinien wysyłać wiadomości o błędach użytkownikom
        # Wartości: "true"/"false" (domyślnie: "true")
        # true: Użytkownicy otrzymują komunikaty o błędach w wiadomościach
        # false: Błędy są tylko logowane, bez informowania użytkowników
        self.enable_error_responses = os.getenv("ENABLE_ERROR_RESPONSES", "true").lower() == "true"
        
        # ENABLE_HANDLER_LOGGING: Czy włączyć szczegółowe logowanie handlerów
        # Wartości: "true"/"false" (domyślnie: "true") 
        # true: Loguje każde wywołanie handlera z informacjami o użytkowniku
        # false: Podstawowe logowanie bez szczegółów handlerów
        self.enable_handler_logging = os.getenv("ENABLE_HANDLER_LOGGING", "true").lower() == "true"
        
        # KuCoin API konfiguracja
        self.kucoin_api_secret = os.getenv("KUCOIN_API_SECRET")
        self.kucoin_api_key = os.getenv("KUCOIN_API_KEY")
        self.kucoin_api_key_passphrase = os.getenv("KUCOIN_API_KEY_PASSPHRASE")
        
        # MEXC API konfiguracja
        self.mexc_api_key = os.getenv("MEXC_API_KEY")
        self.mexc_api_secret = os.getenv("MEXC_API_SECRET")

        # Binance API konfiguracja
        self.binance_api_key = os.getenv("BINANCE_API_KEY")
        self.binance_api_secret = os.getenv("BINANCE_API_SECRET")
        
        # CryptoPanic API konfiguracja
        self.crypto_panic_api_key = os.getenv("CRYPTO_PANIC_API_KEY")

        # GNews API konfiguracja
        self.gnews_api_key = os.getenv("GNEWS_API_KEY")

        # CoinDesk API konfiguracja
        self.coindesk_api_key = os.getenv("COINDESK_API_KEY")
        
        # OpenAI API konfiguracja
        self.openai_api_key = os.getenv("OPENAI_API_KEY")

        # Anthropic API konfiguracja (opcjonalnie - bez klucza SDK bierze ANTHROPIC_AUTH_TOKEN / profil)
        self.anthropic_api_key = os.getenv("ANTHROPIC_API_KEY")

        # Database konfiguracja
        self.database_url = os.getenv("DATABASE_URL")
        self.test_database_url = os.getenv("TEST_DATABASE_URL")

        # Minio Storage konfiguracja
        self.minio_access_key = os.getenv("MINIO_ACCESS_KEY")
        self.minio_secret_key = os.getenv("MINIO_SECRET_KEY")
        self.minio_endpoint = os.getenv("MINIO_ENDPOINT")
        self.minio_secure = os.getenv("MINIO_SECURE")
        self.minio_bucket_name = os.getenv("MINIO_BUCKET_NAME")

        # Local Storage konfiguracja
        self.local_storage_is_enabled = os.getenv("LOCAL_STORAGE_IS_ENABLED", "false").lower() == "true"
        self.local_storage_path = os.getenv("LOCAL_STORAGE_PATH")

        # Janitor bazy (src/db/janitor.py): bez "true" tylko liczy, co by usunął (dry-run)
        self.db_janitor_enabled = os.getenv("DB_JANITOR_ENABLED", "false").strip().lower() in ("1", "true", "yes", "on")

        # Poczta wychodząca (alerty setupów, src/harmonic_alerts.py); bez SMTP_HOST alerty czekają w bazie
        self.smtp_host = os.getenv("SMTP_HOST")
        self.smtp_port = int(os.getenv("SMTP_PORT", "587"))
        self.smtp_username = os.getenv("SMTP_USERNAME")
        self.smtp_password = os.getenv("SMTP_PASSWORD")
        self.smtp_from = os.getenv("SMTP_FROM")
        self.smtp_starttls = os.getenv("SMTP_STARTTLS", "true").strip().lower() in ("1", "true", "yes", "on")
        self.smtp_ssl = os.getenv("SMTP_SSL", "false").strip().lower() in ("1", "true", "yes", "on")

        # Celery konfiguracja
        self.celery_broker_url = os.getenv("CELERY_BROKER_URL")
        self.celery_result_backend = os.getenv("CELERY_RESULT_BACKEND")

        # Konfiguracja autentykacji
        # ADMIN_USERNAME: Nazwa użytkownika administratora systemowego
        self.admin_username = os.getenv("ADMIN_USERNAME", "admin")
        
        # ADMIN_PASSWORD: Hasło administratora systemowego
        self.admin_password = os.getenv("ADMIN_PASSWORD")
        
        # ADMIN_CREATE_FORCE: Czy wymusić tworzenie administratora nawet jeśli istnieje
        # Wartości: "true"/"false" (domyślnie: "false")
        self.admin_create_force = os.getenv("ADMIN_CREATE_FORCE", "false").lower() == "true"
        
        # SESSION_EXPIRY_PERIOD: Okres wygaśnięcia tokenu sesji
        # Format: <number><unit> np. "15h" (15 godzin), "7d" (7 dni), "30m" (30 minut)
        # Domyślnie: "24h" (24 godziny)
        self.session_expiry_period = os.getenv("SESSION_EXPIRY_PERIOD", "24h")
        
        # CSRF_SECRET_KEY: Klucz tajny do generowania tokenów CSRF
        # Jeśli nie ustawiony, zostanie wygenerowany automatycznie (niezalecane w produkcji)
        self.csrf_secret_key = os.getenv("CSRF_SECRET_KEY")
        
        # RATE_LIMIT_REQUESTS_PER_MINUTE: Limit requestów na minutę
        # Domyślnie: 120 (2 requesty na sekundę)
        self.rate_limit_requests_per_minute = int(os.getenv("RATE_LIMIT_REQUESTS_PER_MINUTE", "120"))
        
        # RATE_LIMIT_BURST_SIZE: Dozwolony burst powyżej limitu
        # Domyślnie: 30
        self.rate_limit_burst_size = int(os.getenv("RATE_LIMIT_BURST_SIZE", "30"))
        
        # ENVIRONMENT: Środowisko uruchomieniowe (development, staging, production)
        # Domyślnie: development
        self.environment = os.getenv("ENVIRONMENT", "development")
        
        # CORS_ALLOWED_ORIGINS: Lista dozwolonych originów dla CORS (oddzielone przecinkami)
        # Przykład: "https://example.com,https://www.example.com"
        # Jeśli nie ustawione, użyte zostaną domyślne wartości dla środowiska
        self.cors_allowed_origins_str = os.getenv("CORS_ALLOWED_ORIGINS", "")
        
        # FRONTEND_URL: URL frontendu (używane w produkcji)
        # Przykład: "https://00x097.com"
        self.frontend_url = os.getenv("FRONTEND_URL", "")

        # Walidacja wymaganych zmiennych
        self._validate_required_config()
    
    def _validate_required_config(self):
        """Walidacja wymaganych zmiennych konfiguracyjnych"""
        required_vars = {
            "TELETHON_BOT_TOKEN": self.telethon_bot_token,
            "TELETHON_API_ID": self.telethon_api_id,
            "TELETHON_API_HASH": self.telethon_api_hash,
            "KUCOIN_API_SECRET": self.kucoin_api_secret,
            "KUCOIN_API_KEY": self.kucoin_api_key,
            "KUCOIN_API_KEY_PASSPHRASE": self.kucoin_api_key_passphrase,
            "MEXC_API_KEY": self.mexc_api_key,
            "MEXC_API_SECRET": self.mexc_api_secret,
            "OPENAI_API_KEY": self.openai_api_key,
            "DATABASE_URL": self.database_url,
        }
        
        missing_vars = []
        for var_name, var_value in required_vars.items():
            if not var_value:
                missing_vars.append(var_name)
                logger.error(f"Nie znaleziono {var_name} w zmiennych środowiskowych.")
        
        if missing_vars:
            raise ValueError(f"Brak wymaganych zmiennych środowiskowych: {', '.join(missing_vars)}")
        
        # Ostrzeżenia dla opcjonalnych zmiennych
        if not self.telethon_bot_name:
            logger.warning("Nie znaleziono TELETHON_BOT_NAME w zmiennych środowiskowych.")
        
        if not self.telethon_api_phone:
            logger.warning("Nie znaleziono TELETHON_API_PHONE w zmiennych środowiskowych.")
        
        if not self.telethon_user_id:
            logger.warning("Nie znaleziono TELETHON_USER_ID w zmiennych środowiskowych.")
        
        if not self.telethon_bot_id:
            logger.warning("Nie znaleziono TELETHON_BOT_ID w zmiennych środowiskowych.")
        
        if not self.test_database_url:
            logger.warning("Nie znaleziono TEST_DATABASE_URL w zmiennych środowiskowych.")
        
        # Informacje o opcjonalnych zmiennych Telethon Controller
        # Usunięto sprawdzanie admin users
        
        # Informacje o konfiguracji Celery
        logger.info(f"Konfiguracja Celery: broker={_redact_url(self.celery_broker_url)}, backend={_redact_url(self.celery_result_backend)}")
            
        logger.info(f"Konfiguracja Telegram Controller: error_responses={self.enable_error_responses}, handler_logging={self.enable_handler_logging}")
    
    def get_telegram_admin_users(self) -> List[int]:
        """
        Parsuje i zwraca listę ID administratorów Telegram.
        
        Returns:
            List[int]: Lista ID użytkowników-administratorów
            
        Raises:
            ValueError: Jeśli format ID jest nieprawidłowy
        """
        if not self.telegram_admin_users_str:
            return []
        
        try:
            admin_ids = []
            for user_id in self.telegram_admin_users_str.split(","):
                user_id = user_id.strip()
                if user_id:  # Pomijaj puste stringi
                    admin_ids.append(int(user_id))
            return admin_ids
        except ValueError as e:
            logger.error(f"Błąd parsowania TELEGRAM_ADMIN_USERS: {e}")
            logger.error(f"Oczekiwany format: '123456789,987654321' - otrzymano: '{self.telegram_admin_users_str}'")
            raise ValueError(f"Nieprawidłowy format TELEGRAM_ADMIN_USERS: {e}")
    
    @property
    def telethon_config(self) -> dict:
        """Konfiguracja Telethon jako słownik (podstawowa konfiguracja API)"""
        return {
            'bot_name': self.telethon_bot_name,
            'bot_token': self.telethon_bot_token,
            'api_phone': self.telethon_api_phone,
            'api_id': self.telethon_api_id,
            'api_hash': self.telethon_api_hash,
            'user_id': self.telethon_user_id,
            'bot_id': self.telethon_bot_id
        }
    
    @property
    def telegram_controller_config(self) -> dict:
        """Konfiguracja TelegramController jako słownik (rozszerzona konfiguracja)"""
        return {
            'session_name': self.telegram_session_name,
            # Usunięto admin_users
            'enable_error_responses': self.enable_error_responses,
            'enable_handler_logging': self.enable_handler_logging
        }
    
    @property
    def kucoin_config(self) -> dict:
        """Konfiguracja KuCoin API jako słownik"""
        return {
            'api_secret': self.kucoin_api_secret,
            'api_key': self.kucoin_api_key,
            'api_key_passphrase': self.kucoin_api_key_passphrase
        }
    
    @property
    def mexc_config(self) -> dict:
        """Konfiguracja MEXC API jako słownik"""
        return {
            'api_key': self.mexc_api_key,
            'api_secret': self.mexc_api_secret
        }
    
    @property
    def binance_config(self) -> dict:
        """Konfiguracja Binance API jako słownik"""
        return {
            'api_key': self.binance_api_key,
            'api_secret': self.binance_api_secret
        }

    @property
    def openai_config(self) -> dict:
        """Konfiguracja OpenAI API jako słownik"""
        return {
            'api_key': self.openai_api_key
        }

    @property
    def anthropic_config(self) -> dict:
        """Konfiguracja Anthropic API jako słownik"""
        return {
            'api_key': self.anthropic_api_key
        }
    
    @property
    def crypto_panic_config(self) -> dict:
        """Konfiguracja CryptoPanic API jako słownik"""
        return {
            'api_key': self.crypto_panic_api_key
        }

    @property
    def gnews_config(self) -> dict:
        """Konfiguracja GNews API jako słownik"""
        return {
            'api_key': self.gnews_api_key
        }
    
    @property
    def coindesk_config(self) -> dict:
        """Konfiguracja CoinDesk API jako słownik"""
        return {
            'api_key': self.coindesk_api_key
        }

    @property
    def minio_config(self) -> dict:
        """Konfiguracja Minio jako słownik"""
        # Sprawdź czy wszystkie wymagane parametry są dostępne
        required_params = [self.minio_access_key, self.minio_secret_key, self.minio_endpoint]
        is_enabled = all(param is not None and param.strip() != "" for param in required_params)
        
        return {
            'access_key': self.minio_access_key,
            'secret_key': self.minio_secret_key,
            'endpoint': self.minio_endpoint,
            'secure': self.minio_secure,
            'bucket_name': self.minio_bucket_name,
            'is_enabled': is_enabled
        }

    @property
    def local_storage_config(self) -> dict:
        """Konfiguracja Local Storage jako słownik"""
        return {
            'is_enabled': self.local_storage_is_enabled,
            'storage_path': self.local_storage_path
        }
    
    @property
    def celery_config(self) -> dict:
        """Konfiguracja Celery jako słownik"""
        return {
            'broker_url': self.celery_broker_url,
            'result_backend': self.celery_result_backend
        }
    
    @property
    def auth_config(self) -> dict:
        """Konfiguracja autentykacji jako słownik"""
        return {
            'admin_username': self.admin_username,
            'admin_password': self.admin_password,
            'admin_create_force': self.admin_create_force,
            'session_expiry_period': self.session_expiry_period
        }
    
    @property
    def security_config(self) -> dict:
        """Konfiguracja bezpieczeństwa jako słownik"""
        return {
            'csrf_secret_key': self.csrf_secret_key,
            'rate_limit_requests_per_minute': self.rate_limit_requests_per_minute,
            'rate_limit_burst_size': self.rate_limit_burst_size
        }
    
    @property
    def cors_config(self) -> dict:
        """Konfiguracja CORS jako słownik"""
        return {
            'environment': self.environment,
            'allowed_origins': self.get_cors_allowed_origins(),
            'frontend_url': self.frontend_url
        }
    
    def get_cors_allowed_origins(self) -> list:
        """
        Zwraca listę dozwolonych originów dla CORS.
        
        W development: localhost:3000
        W production: 00x097.com i inne skonfigurowane originy
        
        Returns:
            list: Lista dozwolonych originów
        """
        origins = []
        
        # Dodaj originy z env var jeśli ustawione
        if self.cors_allowed_origins_str:
            origins.extend([
                origin.strip() 
                for origin in self.cors_allowed_origins_str.split(",") 
                if origin.strip()
            ])
        
        # Dodaj frontend_url jeśli ustawione
        if self.frontend_url and self.frontend_url not in origins:
            origins.append(self.frontend_url)
        
        # Domyślne originy w zależności od środowiska
        if self.environment == "development":
            dev_origins = [
                "http://localhost:3000",
                "http://127.0.0.1:3000",
                "http://localhost:9090",  # Dla Swagger UI
                "http://127.0.0.1:9090",
            ]
            for origin in dev_origins:
                if origin not in origins:
                    origins.append(origin)
        elif self.environment in ("staging", "production"):
            prod_origins = [
                "https://00x097.com",
                "https://www.00x097.com",
            ]
            for origin in prod_origins:
                if origin not in origins:
                    origins.append(origin)
        
        return origins
    
    def get_api_config(self, exchange: str) -> Optional[dict]:
        """Pobierz konfigurację API dla określonej giełdy"""
        exchange_configs = {
            'kucoin': self.kucoin_config,
            'mexc': self.mexc_config
        }
        return exchange_configs.get(exchange.lower())

    def is_exchange_configured(self, exchange: str) -> bool:
        """Sprawdź czy giełda jest skonfigurowana"""
        config = self.get_api_config(exchange)
        if not config:
            return False
        
        # Sprawdź czy wszystkie wymagane klucze są obecne
        if exchange.lower() == 'kucoin':
            return all([config.get('api_secret'), config.get('api_key'), config.get('api_key_passphrase')])
        elif exchange.lower() == 'mexc':
            return all([config.get('api_key'), config.get('api_secret')])
        
        return False

    def get_database_url(self) -> str:
        """Pobierz URL bazy danych"""
        return self.database_url
    
    def get_test_database_url(self) -> str:
        """Pobierz URL testowej bazy danych"""
        if not self.test_database_url:
            logger.warning("TEST_DATABASE_URL nie jest ustawiony! Testy mogą działać niestabilnie.")
        return self.test_database_url

# Instancja globalna konfiguracji
config = Config()
