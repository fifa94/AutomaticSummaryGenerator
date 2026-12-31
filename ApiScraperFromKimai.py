from urllib import response
import calendar
import requests
from datetime import datetime, timedelta
from docx import Document
from docx.shared import Pt, RGBColor
import os, ssl, smtplib
from email.message import EmailMessage
from dotenv import load_dotenv, find_dotenv

load_dotenv(find_dotenv())
URL_LIST = [
    "http://192.168.100.10:8001",
    "http://192.168.191.211:8001"
]
#API_URL = os.getenv('KIMAI_API_URL', 'http://192.168.100.10:8001/api/timesheets')
#ACTIVITIES_URL = os.getenv('KIMAI_ACTIVITIES_URL', 'http://192.168.100.10:8001/api/activities')
API_URL = os.getenv('KIMAI_API_URL')
ACTIVITIES_URL = os.getenv('KIMAI_ACTIVITIES_URL')
# Prázdné = všechny viditelné aktivity
PROJECT_TITLE = os.getenv('KIMAI_PROJECT_TITLE', '').strip()
BEARER_TOKEN = os.getenv('KIMAI_API_TOKEN')
OUTPUT_DIR = os.getenv('OUTPUT_DIR', '/app/output')
USERNAME = "admin"
HOURLY_RATE = 350  # Kč za hodinu
ROUNDING_MINUTES = 15
# Maximální povolené navýšení ze zaokrouhlení vůči skutečně odpracovanému času (1/3 = 33,3 %)
MAX_ROUNDING_OVERHEAD_RATIO = 1 / 3
CONCRETE_ROUNDING_MODES = ('settlement', 'up')

# Způsoby zaokrouhlení nabízené v UI: klíč -> (název, popis)
ROUNDING_MODES = {
    'auto': (
        'Automaticky nejvýhodnější',
        'Porovná oba způsoby a vybere ten s více hodinami, který nepřekročí limit zaokrouhlení (+33 % oproti skutečnosti).',
    ),
    'settlement': (
        'S měsíčním vyrovnáním',
        'Začátek i konec se zaokrouhlí dolů na čtvrthodinu (od 55. minuty na celou hodinu) '
        'a chybějící minuty se přičtou jedním řádkem na konci výkazu.',
    ),
    'up': (
        'Nahoru po záznamech',
        'Délka každého záznamu se zaokrouhlí nahoru na započatou čtvrthodinu.',
    ),
}
DEFAULT_ROUNDING_MODE = 'auto'


class RoundingLimitExceededError(ValueError):
    """Zaokrouhlení překročilo povolený limit oproti skutečně odpracovanému času."""

# Identifikační údaje reportu — plní se z env (na serveru), v kódu jsou jen neutrální zástupné hodnoty
WORKER_FULLNAME = os.getenv('REPORT_WORKER_FULLNAME', 'Jméno Příjmení')
WORKER_SIGNNAME = os.getenv('REPORT_WORKER_SIGNNAME', WORKER_FULLNAME)
EMPLOYER_NAME = os.getenv('REPORT_EMPLOYER', 'Zaměstnavatel')
SUPERVISOR_NAME = os.getenv('REPORT_SUPERVISOR', 'Odpovědný pracovník')
AGREEMENT_NO = os.getenv('REPORT_AGREEMENT_NO', 'X/RRRR')
AGREEMENT_DATE = os.getenv('REPORT_AGREEMENT_DATE', 'DD.MM.RRRR')
REPORT_CITY = os.getenv('REPORT_CITY', 'Praze')
CZECH_MONTHS = {
    1:  'leden',
    2:  'únor',
    3:  'březen',
    4:  'duben',
    5:  'květen',
    6:  'červen',
    7:  'červenec',
    8:  'srpen',
    9:  'září',
    10: 'říjen',
    11: 'listopad',
    12: 'prosinec'
}


def get_sign_date(data):
    """Datum podpisu = poslední den vykazovaného měsíce (stejného jako v nadpisu)."""
    first = data[0]["Date"]
    last_day = calendar.monthrange(first.year, first.month)[1]
    return first.replace(day=last_day).strftime('%d.%m.%Y')


def activity_matches_project(activity):
    if activity.get('visible') is not True:
        return False
    return not PROJECT_TITLE or activity.get('parentTitle') == PROJECT_TITLE


class ApiScraperFromKimai:
    def __init__(self, base_url: str, api_key: str, username: str,
                 rounding_mode: str = DEFAULT_ROUNDING_MODE):
        if rounding_mode not in ROUNDING_MODES:
            raise ValueError(f"Neznámý způsob zaokrouhlení: {rounding_mode}")
        self.rounding_mode = rounding_mode
        self.base_url = base_url
        self.api_key = api_key
        self.username = username
        self.headers = {"Authorization": f"Bearer {self.api_key}"}

    def get_active_activity_ids(self):
        activities_url = f"{self.base_url}/api/activities"
        response = requests.get(activities_url, headers=self.headers, timeout=10)
        if response.status_code != 200:
            print("Chyba při stahování aktivit:", response.status_code, response.text)
            return []
        activities = response.json()
        ids = [a['id'] for a in activities if activity_matches_project(a)]
        print(f"Aktivní activity IDs pro '{PROJECT_TITLE or 'všechny projekty'}': {ids}")
        return ids

    def get_timesheets(self, begin=None, end=None):
        params = {'size': 10000}
        if begin is not None:
            params['begin'] = begin.strftime('%Y-%m-%dT00:00:00')
        if end is not None:
            params['end'] = end.strftime('%Y-%m-%dT23:59:59')
        response = requests.get(self.base_url + "/api/timesheets", headers=self.headers,
                                params=params, timeout=15)
        if response.status_code != 200:
            print("Chyba při stahování dat:", response.status_code, response.text)
            return None
        return response.json()

    @staticmethod
    def resolve_period(period_start=None, period_end=None):
        """Vrátí (start_date, end_date) jako date. Bez zadání = celý minulý měsíc."""
        if period_start is not None and period_end is not None:
            return period_start, period_end

        current_date = datetime.now()
        SMTP_TO_OVERRIDE = os.getenv('SMTP_TO_OVERRIDE')
        is_test = SMTP_TO_OVERRIDE is not None and SMTP_TO_OVERRIDE.strip() != ""
        if is_test:
            first_day = datetime(current_date.year, current_date.month, 1).date()
        elif current_date.month == 1:
            first_day = datetime(current_date.year - 1, 12, 1).date()
        else:
            first_day = datetime(current_date.year, current_date.month - 1, 1).date()

        if first_day.month == 12:
            last_day = datetime(first_day.year, 12, 31).date()
        else:
            last_day = (datetime(first_day.year, first_day.month + 1, 1) - timedelta(days=1)).date()
        return first_day, last_day

    def _fetch_records(self, period_start=None, period_end=None):
        """Stáhne a odfiltruje platné záznamy z Kimai. Vrací (records | None, start_date, end_date)."""
        start_date, end_date = self.resolve_period(period_start, period_end)

        timesheets = self.get_timesheets(begin=start_date, end=end_date)
        if timesheets is None:
            print("Nepodařilo se získat timesheety.")
            return None, start_date, end_date

        active_ids = self.get_active_activity_ids()
        records = []
        for ts in timesheets:
            if not ts.get("end"):
                continue  # běžící záznam ještě nemá konec
            begin_dt = datetime.strptime(ts["begin"], "%Y-%m-%dT%H:%M:%S%z").replace(second=0)
            end_dt = datetime.strptime(ts["end"], "%Y-%m-%dT%H:%M:%S%z").replace(second=0)
            activity_id = ts.get('activity', {}).get('id') if isinstance(ts.get('activity'), dict) else ts.get('activity')
            if (start_date <= begin_dt.date() <= end_date and ts.get('billable') is True
                    and activity_id in active_ids and end_dt > begin_dt):
                records.append((begin_dt, end_dt))

        # Seřadit záznamy od nejstaršího po nejmladší
        records.sort()
        return records, start_date, end_date

    @staticmethod
    def _row_minutes(row):
        hours, minutes = row["Duration"].split(":")
        return int(hours) * 60 + int(minutes)

    def _evaluate_mode(self, mode, records, settlement_date=None):
        """Spočítá výsledek jedné konkrétní varianty zaokrouhlení a ověří limit navýšení."""
        raw_minutes = sum(int((end_dt - begin_dt).total_seconds() // 60) for begin_dt, end_dt in records)
        if mode == 'settlement':
            rows = self._round_with_settlement(records, settlement_date=settlement_date)
        else:
            rows = self._round_up(records)

        rounded_minutes = sum(self._row_minutes(r) for r in rows)
        extra_minutes = rounded_minutes - raw_minutes
        overhead_ratio = (extra_minutes / raw_minutes) if raw_minutes > 0 else 0.0
        within_limit = raw_minutes == 0 or overhead_ratio <= MAX_ROUNDING_OVERHEAD_RATIO + 1e-9

        return {
            'mode': mode,
            'name': ROUNDING_MODES[mode][0],
            'rows': rows,
            'raw_minutes': raw_minutes,
            'rounded_minutes': rounded_minutes,
            'extra_minutes': extra_minutes,
            'raw_hours': raw_minutes / 60,
            'rounded_hours': rounded_minutes / 60,
            'extra_hours': extra_minutes / 60,
            'overhead_pct': round(overhead_ratio * 100, 1),
            'within_limit': within_limit,
        }

    def evaluate_records(self, records, settlement_date=None):
        """Porovná všechny varianty zaokrouhlení, vybere aktivní a vyhodnotí bezpečnostní limit."""
        variants = [self._evaluate_mode(mode, records, settlement_date=settlement_date)
                    for mode in CONCRETE_ROUNDING_MODES]
        variants_by_mode = {v['mode']: v for v in variants}

        valid_variants = [v for v in variants if v['within_limit']]
        best_valid = max(valid_variants, key=lambda v: (v['rounded_minutes'], v['mode'] == 'up')) if valid_variants else None

        if self.rounding_mode == 'auto':
            selected = best_valid or min(variants, key=lambda v: v['extra_minutes'])
        else:
            selected = variants_by_mode[self.rounding_mode]

        max_pct = round(MAX_ROUNDING_OVERHEAD_RATIO * 100)
        limit_error = None
        if not selected['within_limit']:
            if self.rounding_mode == 'auto':
                limit_error = (
                    f"Žádná varianta zaokrouhlení neprošla kontrolou (max. +{max_pct} % "
                    f"ze skutečných {selected['raw_hours']:.2f} h). Odeslání je zablokováno."
                )
            else:
                limit_error = (
                    f"Zaokrouhlení „{selected['name']}“ přidává +{selected['extra_hours']:.2f} h "
                    f"(+{selected['overhead_pct']:.1f} %), což překračuje limit {max_pct} % "
                    f"ze skutečných {selected['raw_hours']:.2f} h. Odeslání je zablokováno."
                )

        return {
            'configured_mode': self.rounding_mode,
            'selected_mode': selected['mode'],
            'best_valid_mode': best_valid['mode'] if best_valid else None,
            'raw_minutes': selected['raw_minutes'],
            'raw_hours': selected['raw_hours'],
            'max_overhead_pct': max_pct,
            'within_limit': selected['within_limit'],
            'limit_error': limit_error,
            'rows': selected['rows'],
            'variants': variants,
        }

    def evaluate_timesheets(self, period_start=None, period_end=None):
        """Stáhne záznamy a vrátí kompletní porovnání variant zaokrouhlení (nebo None bez dat)."""
        records, _, end_date = self._fetch_records(period_start, period_end)
        if not records:
            return None
        return self.evaluate_records(records, settlement_date=end_date)

    def process_timesheets(self, period_start=None, period_end=None, enforce_limit=True):
        records, _, end_date = self._fetch_records(period_start, period_end)
        if records is None:
            return None
        if not records:
            print("Zpracování dokončeno.")
            return []

        evaluation = self.evaluate_records(records, settlement_date=end_date)
        if enforce_limit and not evaluation['within_limit']:
            raise RoundingLimitExceededError(evaluation['limit_error'])

        print("Zpracování dokončeno.")
        return evaluation['rows']

    @staticmethod
    def _make_row(date, from_time, to_time):
        total_minutes = int((to_time - from_time).total_seconds() // 60)
        return {
            "Date": date,
            "From": from_time.strftime("%H:%M"),
            "To": to_time.strftime("%H:%M"),
            "Duration": f"{total_minutes // 60}:{total_minutes % 60:02d}"
        }

    def _round_up(self, records):
        """Každý záznam zvlášť nahoru na započatou čtvrthodinu."""
        rows = []
        previous_end = previous_rounded_end = None
        for begin_dt, end_dt in records:
            from_time, to_time = self.round_record(begin_dt, end_dt)
            # Navazující záznamy se zaokrouhlením nesmí překrýt
            if previous_end is not None and previous_end <= begin_dt and from_time < previous_rounded_end:
                to_time += previous_rounded_end - from_time
                from_time = previous_rounded_end
            previous_end, previous_rounded_end = end_dt, to_time
            rows.append(self._make_row(begin_dt, from_time, to_time))
        return rows

    def _round_with_settlement(self, records, settlement_date=None):
        """Zaokrouhlí začátek i konec a ztracené minuty přičte jedním řádkem na konci."""
        rows = []
        difference = 0
        for begin_dt, end_dt in records:
            from_time = self.round_time(begin_dt)
            to_time = self.round_time(end_dt)
            difference += int(((end_dt - begin_dt) - (to_time - from_time)).total_seconds() // 60)
            rows.append(self._make_row(begin_dt, from_time, to_time))

        # Záporný rozdíl = zaokrouhlením se nic neztratilo, není co přičítat
        if difference > 0 and records:
            hours, minutes = divmod(difference, 60)
            settlement = timedelta(hours=hours, minutes=45) if minutes < 45 else timedelta(hours=hours + 1)
            if settlement_date is not None:
                noon = datetime(settlement_date.year, settlement_date.month, settlement_date.day, 12, 0)
            else:
                last_record = records[-1][0]
                last_day = calendar.monthrange(last_record.year, last_record.month)[1]
                noon = last_record.replace(day=last_day, hour=12, minute=0, second=0, microsecond=0)
            rows.append(self._make_row(noon, noon, noon + settlement))
        return rows

    @staticmethod
    def round_time(time):
        """Dolů na čtvrthodinu, od 55. minuty nahoru na celou hodinu."""
        if time.minute >= 55:
            return time + timedelta(minutes=60 - time.minute)
        return time - timedelta(minutes=time.minute % ROUNDING_MINUTES)

    @staticmethod
    def round_record(begin_dt, end_dt):
        """Začátek na nejbližší čtvrthodinu, délka nahoru na každou započatou čtvrthodinu."""
        begin_minutes = begin_dt.hour * 60 + begin_dt.minute
        shift = (begin_minutes + ROUNDING_MINUTES // 2) // ROUNDING_MINUTES * ROUNDING_MINUTES - begin_minutes
        from_time = begin_dt + timedelta(minutes=shift)

        minutes = int((end_dt - begin_dt).total_seconds() // 60)
        rounded_minutes = -(-minutes // ROUNDING_MINUTES) * ROUNDING_MINUTES
        return from_time, from_time + timedelta(minutes=rounded_minutes)


class DocumentGenerator:
    def __init__(self, data, hourly_rate):
        self.data = data
        self.hourly_rate = hourly_rate
        self.file_name = ""

    def generate_document(self):
        if self.data is None or len(self.data) == 0:
            print("Žádná data k vytvoření dokumentu.")
            return

        heading_month = CZECH_MONTHS[self.data[0]["Date"].month]
        doc_year = self.data[0]["Date"].year

        sign_date = get_sign_date(self.data)

        doc = Document()

        headingText = f'Výkaz odpracované doby zaměstnancem u dohody o pracovní činnosti za měsíc {heading_month} roku {doc_year}'
        heading = doc.add_heading(headingText, level=1)
        runHeading = heading.runs[0]
        runHeading.font.name = 'Arial'
        runHeading.font.size = Pt(16)
        runHeading.bold = True
        runHeading.font.color.rgb = RGBColor(0, 0, 0)

        intro = doc.add_paragraph()
        run = intro.add_run("Práce je po dohodě smluvních stran vykonávána na dálku. V souladu s § 87a zákoníku práce si bude zaměstnanec pracovní dobu do směn při práci na dálku rozvrhovat sám, práce nebude vykonávána ve dnech svátků, víkendů a v čase od 22:00 do 6:00 hod. Délka směny nesmí přesáhnout 12 hodin. Zároveň se zaměstnanec zavazuje, že při práci na dálku bude dodržovat příslušná ustanovení zákoníku práce upravující přestávky v práci a nepřetržitého denního a týdenního odpočinku.")
        run.font.name = 'Arial'
        run.font.size = Pt(11)

        worker = doc.add_paragraph()
        worker_run = worker.add_run(f'Zaměstnanec: {WORKER_FULLNAME}')
        worker_run.font.name = 'Arial'

        table = doc.add_table(rows=1, cols=3)

        hdr_cells = table.rows[0].cells
        hdr_cells[0].text = 'Datum'
        hdr_cells[1].text = 'V čase od:do (včetně uvedení času přestávky)'
        hdr_cells[2].text = 'Počet hodin'

        workedHours = 0

        def duration_to_minutes(dur: str) -> float:
            dur = dur.strip()
            parts = dur.split(':')
            if len(parts) != 2:
                raise ValueError(f"Neplatný formát trvání: {dur}")
            hours, minutes = parts
            intMinutes = int(minutes)
            if int(intMinutes) > 0:
                intMinutes = intMinutes / 60
            else:
                intMinutes = 0
            return int(hours) + float(intMinutes)

        for row in self.data:
            row_cells = table.add_row().cells
            formatted_date = row["Date"].strftime('%d.%m.%Y')
            values = [
                formatted_date,
                f"{row['From']} – {row['To']}",
                duration_to_minutes(row['Duration'])
            ]
            workedHours += duration_to_minutes(row['Duration'])
            for i, value in enumerate(values):
                row_cells[i].text = str(value)

        row_cells = table.add_row().cells
        row_cells[1].text = 'Počet hodin odpracovaných celkem/měsíc'
        row_cells[2].text = f'{workedHours:.2f}'

        worker_location = doc.add_paragraph()
        worker_location.add_run(f'V {REPORT_CITY} dne {sign_date}').font.name = 'Arial'

        worker_sign = doc.add_paragraph()
        worker_sign.add_run(f'Podpis zaměstnance: {WORKER_SIGNNAME}').font.name = 'Arial'

        paragraphtext = f'Potvrzení o převzetí dokončené práce na základě dohody o dohody o pracovní činnosti č. {AGREEMENT_NO} za měsíc {heading_month} roku {doc_year}.'
        legalParagraph2 = doc.add_paragraph()
        legalParagraph2_run = legalParagraph2.add_run(paragraphtext)
        legalParagraph2_run.font.name = 'Arial'
        legalParagraph2_run.bold = True

        summary_par = doc.add_paragraph()
        run1 = summary_par.add_run('Práci, k níž se ')
        run1.font.name = 'Arial'
        run2 = summary_par.add_run(WORKER_FULLNAME)
        run2.font.name = 'Arial'
        run2.bold = True
        run3 = summary_par.add_run(f' zavázal na základě dohody ze dne {AGREEMENT_DATE}, převzal odpovědný pracovník {EMPLOYER_NAME}, {SUPERVISOR_NAME}, ve sjednaném rozsahu a kvalitě.Při provedení práce bylo odpracováno celkem {workedHours:.2f} hodin. K výplatě dle dohody náleží pracovníkovi částka ve výši {workedHours * self.hourly_rate:.2f}Kč.')
        run3.font.name = 'Arial'

        worker_location2 = doc.add_paragraph()
        worker_location2.add_run(f'V {REPORT_CITY} dne {sign_date}').font.name = 'Arial'

        ControllerWorkerSign = doc.add_paragraph()
        ControllerWorkerSign.add_run('Podpis odpovědného pracovníka:').font.name = 'Arial'

        check_date = doc.add_paragraph()
        check_date.add_run('Kontrola a proplacení provedeno dne                                       podpis:  ').font.name = 'Arial'

        os.makedirs(OUTPUT_DIR, exist_ok=True)
        safe_name = WORKER_SIGNNAME.replace(' ', '_')
        file_name = f'{safe_name}_Export_Měsíc_{heading_month}_{doc_year}.docx'
        self.file_name = os.path.join(OUTPUT_DIR, file_name)
        doc.save(self.file_name)
        print(f'Dokument uložen jako {self.file_name}')

    def get_file_name(self):
        return self.file_name


class SendEmail:
    def __init__(self, smtp_server, port, username, password):
        self.smtp_server = smtp_server
        self.port = port
        self.username = username
        self.password = password

    def send_email(self, attachment_path, recipient):
        msg = EmailMessage()
        msg['From'] = self.username
        msg['To'] = recipient
        msg['Subject'] = f"Výkaz odpracované doby - {WORKER_SIGNNAME}"
        msg.set_content(f"Dobrý den,\n\nv příloze zasílám výkaz odpracované doby za uplynulý měsíc.\n\nS pozdravem,\n{WORKER_SIGNNAME}")

        with open(attachment_path, 'rb') as f:
            file_data = f.read()
        msg.add_attachment(
            file_data,
            maintype="application",
            subtype="vnd.openxmlformats-officedocument.wordprocessingml.document",
            filename=os.path.basename(attachment_path),
        )
        context = ssl.create_default_context()
        try:
            with smtplib.SMTP(self.smtp_server, self.port, timeout=10) as smtp:
                smtp.ehlo()
                smtp.starttls(context=context)
                smtp.ehlo()
                smtp.login(self.username, self.password)
                smtp.send_message(msg)
                print("E-mail byl úspěšně odeslán.")
            return True
        except Exception as e:
            print("Chyba při odesílání e-mailu:", e)
            return False


def is_host_reachable(url, timeout=3):
    try:
        requests.get(url, timeout=timeout)
        return True
    except requests.exceptions.RequestException:
        return False


if __name__ == "__main__":

    if is_host_reachable(URL_LIST[0]):
        active_host = URL_LIST[0]
    else:
        active_host = URL_LIST[1]

    scraper = ApiScraperFromKimai(active_host, BEARER_TOKEN, USERNAME)
    ACTIVITIES_URL = ACTIVITIES_URL or f"{active_host}/api/activities"

    try:
        data = scraper.process_timesheets()
    except RoundingLimitExceededError as e:
        print(f"Kontrola zaokrouhlení selhala: {e}")
        raise SystemExit(1)
    if not data:
        print("Nepodařilo se získat data z Kimai — končím s chybou.")
        raise SystemExit(1)

    document = DocumentGenerator(data, HOURLY_RATE)
    document.generate_document()

    smtp_user = os.getenv('SMTP_USER')
    smtp_pass = os.getenv('SMTP_PASS')
    smtp_to = os.getenv('SMTP_TO_OVERRIDE') or os.getenv('SMTP_TO')
    if document.get_file_name() and smtp_user and smtp_pass and smtp_to:
        email = SendEmail("smtp.gmail.com", 587, smtp_user, smtp_pass)
        if not email.send_email(document.get_file_name(), smtp_to):
            raise SystemExit(1)
    elif not document.get_file_name():
        print("Dokument nebyl vytvořen — e-mail nebyl odeslán.")
        raise SystemExit(1)
    else:
        print("SMTP proměnné nejsou nastaveny — e-mail nebyl odeslán.")
        raise SystemExit(1)
