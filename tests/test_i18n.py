"""Tests for locale and time formatting helpers."""

from i18n import app_name, format_full_date, format_time, format_time_compact, normalize_time_format, t


class TestAppName:
    def test_defaults_to_brainrotguard_in_english(self):
        assert app_name("en") == "BrainRotGuard"

    def test_uses_hjernevakt_in_norwegian(self):
        assert app_name("nb") == "HjerneVakt"


class TestNormalizeTimeFormat:
    def test_defaults_to_locale(self):
        assert normalize_time_format(None) == "locale"
        assert normalize_time_format("garbage") == "locale"

    def test_normalizes_aliases(self):
        assert normalize_time_format("24hour") == "24h"
        assert normalize_time_format("12hr") == "12h"


class TestFormatTime:
    def test_en_locale_defaults_to_12h(self):
        assert format_time("20:00", "en") == "8 PM"

    def test_nb_locale_defaults_to_24h(self):
        assert format_time("20:00", "nb") == "20:00"

    def test_forced_24h_overrides_locale(self):
        assert format_time("20:00", "en", time_format="24h") == "20:00"

    def test_forced_12h_overrides_locale(self):
        assert format_time("20:00", "nb", time_format="12h") == "8 PM"


class TestFormatTimeCompact:
    def test_compact_12h(self):
        assert format_time_compact("20:00", "en") == "8p"

    def test_compact_24h(self):
        assert format_time_compact("20:00", "en", time_format="24h") == "20"


class TestFormatFullDate:
    def test_english(self):
        assert format_full_date("2014-06-05", "en") == "5 June 2014"

    def test_norwegian(self):
        assert format_full_date("2014-06-05", "nb") == "5. juni 2014"

    def test_missing_or_invalid_date_gives_none(self):
        assert format_full_date(None, "en") is None
        assert format_full_date("junk", "en") is None


class TestReconnectStrings:
    def test_norwegian(self):
        assert t("nb", "Connection lost") == "Mistet forbindelsen"
        assert (t("nb", "The video will continue when the connection is back.")
                == "Videoen fortsetter når forbindelsen er tilbake.")


class TestRequestDeliveryStrings:
    """Norwegian for the waiting page's new states and the reminder."""

    def test_reminder_strings_keep_their_placeholders(self):
        assert t("nb", "Still waiting for an answer: {title}", title="Sintel") == "Venter fortsatt på svar: Sintel"
        assert t("nb", "{name} is still waiting for an answer: {title}", name="Sam", title="Sintel") == (
            "Sam venter fortsatt på svar: Sintel"
        )

    def test_english_falls_back_to_the_key(self):
        assert t("en", "Still waiting for an answer: {title}", title="Sintel") == "Still waiting for an answer: Sintel"

    def test_waiting_page_strings(self):
        assert t("nb", "Sending your request...") == "Sender forespørselen din..."
        assert t("nb", "Can't reach your grown-up right now") == "Får ikke kontakt med en voksen akkurat nå"
        assert t("nb", "Ask them in person. Your request is saved and we'll keep trying.") == (
            "Si fra til en voksen. Forespørselen din er lagret, og vi prøver igjen."
        )
        assert t("nb", "No answer yet") == "Ikke noe svar ennå"
        assert t("nb", "Your request is saved. You can watch something else and check Requests later.") == (
            "Forespørselen din er lagret. Du kan se noe annet og sjekke Forespørsler senere."
        )


class TestApprovalCardStrings:
    def test_norwegian(self):
        assert t("nb", "Age-restricted on YouTube") == "Aldersbegrenset på YouTube"
        assert t("nb", "Live now") == "Sendes direkte nå"
        assert t("nb", "Not started yet") == "Ikke startet ennå"
        assert t("nb", "Published:") == "Publisert:"
        assert t("nb", "Live") == "Direkte"
