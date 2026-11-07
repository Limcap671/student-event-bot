from zoneinfo import ZoneInfo

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")
    bot_token: str
    admin_ids: str
    database_url: str
    timezone: str = "Europe/Moscow"
    google_spreadsheet_id: str
    google_sheet_name: str = "Bot"
    google_credentials_file: str = "secrets/google-service-account.json"
    import_id_column: str = "ID ответа"
    import_username_column: str = "Telegram"
    import_name_column: str = "ФИО"
    import_group_column: str = "Группа"
    import_vk_column: str = "Ссылка на VK"

    @property
    def admins(self) -> set[int]:
        return {int(value.strip()) for value in self.admin_ids.split(",") if value.strip()}

    def check(self) -> None:
        if not self.bot_token or not self.admins or not self.google_spreadsheet_id:
            raise ValueError("Заполните BOT_TOKEN, ADMIN_IDS и GOOGLE_SPREADSHEET_ID")
        ZoneInfo(self.timezone)
