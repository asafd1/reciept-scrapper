"""Deterministic first-page rules for the recurring bills we have sampled."""
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
import re


VENDORS = {
    'ituran': ('Ituran', ('ituran', 'איתוראן')),
    'cellcom': ('Cellcom', ('cellcom', 'celcom', 'סלקום')),
    'iec': ('IEC', ('iec.co.il', 'חברת החשמל', 'elc_', 'iec')),
    'mei-avivim': ('Mei Avivim', ('mei avivim', 'meiavivim', 'מי אביבים')),
    'bezeq': ('Bezeq', ('bezeq', 'בזק')),
    'arnona-tel-aviv': ('Arnona Tel Aviv', ('arnona', 'ארנונה')),
    'icon-fitness': ('Icon Fitness', ('icon fitness', 'iconfitness', 'אייקון פיטנס')),
    '019': ('019 Mobile', ('019mobile', '019 mobile', '019')),
}
PERIOD_VENDORS = {'iec', 'mei-avivim', 'arnona-tel-aviv'}
PARSER_VERSION = 3
PROPERTY_ID_FIRST_VERSION = 3
MONEY = r'(-?\d[\d,]*\.\d{2})'
DATE = r'\d{1,2}[./]\d{1,2}[./](?:20\d{2}|\d{2})(?!\d)'


def identify_vendor(name: str) -> str | None:
    name = re.sub(r'[-_]+', ' ', name.casefold())
    for vendor, (_, aliases) in VENDORS.items():
        for alias in aliases:
            if re.search(r'(?<!\w)' + re.escape(alias.rstrip('_')) + r'(?!\w)', name):
                return vendor
            if alias in ('cellcom', 'celcom') and name.startswith(alias + 'inv.'):
                return vendor
    return None


@dataclass(frozen=True)
class ParsedDocument:
    kind: str
    reference: str | None = None
    account: str | None = None
    issue_date: date | None = None
    period_start: date | None = None
    period_end: date | None = None
    billed: int | None = None
    due: int | None = None
    paid: int | None = None
    payment_date: date | None = None
    evidence: str = ''
    related_invoice: str | None = None
    service: str | None = None
    property_id: str | None = None


def capture(pattern: str, text: str) -> str | None:
    matches = set(re.findall(pattern, text, re.M))
    return matches.pop() if len(matches) == 1 else None


def money(pattern: str, text: str) -> int | None:
    result = capture(pattern, text)
    return int(Decimal(result.replace(',', '')) * 100) if result else None


def as_date(value: str | None) -> date | None:
    if value:
        value = value.replace('.', '/')
        for fmt in ('%d/%m/%Y', '%d/%m/%y'):
            try:
                return datetime.strptime(value, fmt).date()
            except ValueError:
                pass
    return None


def ordered_period(pattern: str, text: str) -> tuple[date | None, date | None]:
    match = re.search(pattern, text)
    if match:
        first, second = (as_date(value) for value in match.groups())
        if first and second and first != second:
            return min(first, second), max(first, second)
    return None, None


def cellcom_service(text: str) -> str | None:
    """Classify by subscriber-detail headings, which identify the billed service."""
    home = re.search(r'\b(?:TV פירוט למנוי סלקום|פירוט לאינטרנט ביתי)\b', text, re.I)
    mobile = re.search(r'^\s*05\d-\d{7}[ \t]+פירוט למנוי[ \t]*$', text, re.M)
    if home and not mobile:
        return 'Home Internet & TV'
    if mobile and not home:
        return 'Mobile'
    return None


def parse_pdf(vendor: str, data: bytes, tessdata: str | None = None) -> ParsedDocument:
    import pymupdf

    try:
        with pymupdf.open(stream=data, filetype='pdf') as doc:
            page = doc[0]
            raw = page.get_text()
            ordered = page.get_text(sort=True)
            if vendor == 'icon-fitness' and not raw.strip() and len(doc) == 1:
                return parse_icon_scan(pymupdf, page, tessdata)
            service = cellcom_service('\n'.join(page.get_text() for page in doc[1:5])) if vendor == 'cellcom' else None
    except (RuntimeError, ValueError, IndexError):
        return ParsedDocument('unreadable')
    return parse_page(vendor, raw, ordered, service=service)


def parse_page(vendor: str, raw: str, ordered: str, *, service: str | None = None) -> ParsedDocument:
    day = f'({DATE})'
    date_pair = day + r'[^\S\n]*-[^\S\n]*' + day
    if vendor == 'bezeq':
        if 'פירוט חיובים בגין שירותי בזק לשנת' in raw and 'סיכום שנתי' in raw:
            return ParsedDocument('annual summary', issue_date=as_date(capture(day + r' *: *תאריך', raw)),
                                  evidence='Page 1 · annual summary; excluded from monthly totals')
        start, end = ordered_period(date_pair + r'\s*:\s*תקופת החשבון', raw)
        return ParsedDocument('statement', reference=capture(r'(\d{6,}) *חשבונית מספר', raw),
                              account=capture(r'([\d/]+) *מספר לקוח', raw),
                              issue_date=as_date(capture(day + r' *תאריך עריכת החשבון', raw)),
                              period_start=start, period_end=end,
                              billed=money(r'^ *' + MONEY + r' *סה"כ החשבונית *$', raw),
                              due=money(r'^ *₪? *' + MONEY + r' *סה"כ לתשלום כולל מע"מ *$', raw),
                              evidence='Page 1 · invoice total and total due including VAT')
    if vendor == 'arnona-tel-aviv':
        if 'חשבון ארנונה לתקופה' in raw:
            return parse_arnona_portal(raw, ordered, day, date_pair)
        start, end = ordered_period(r'חשבון ארנונה כללית לתקופה *' + date_pair, raw)
        charge_table = re.search(r'פירוט החיוב/זיכוי\s*([^\f]+?)הכול-סך', raw)
        charges = re.findall(r'^ *' + MONEY + r' *\n *\d{1,3}(?=\s)', charge_table[1], re.M) if charge_table else []
        due = money(MONEY + r' +החשבון יוצג לחברת האשראי[^\n]*סך הכל לתשלום בש"ח', raw)
        subtotal = sum(int(Decimal(value.replace(',', '')) * 100) for value in charges)
        return ParsedDocument('statement', reference=capture(r'מספר השובר *(\d{6,})', raw),
                              account=capture(r'מספר חשבון הלקוח *(\d{6,})', raw),
                              property_id=capture(r'מספר הנכס[ \t]+(\d{6,})', raw),
                              issue_date=as_date(capture(day + r' *\n *1\s*\. פרטי הנכס', raw)),
                              period_start=start, period_end=end, billed=due if charges and subtotal == due else None,
                              due=due, paid=money(r'ש"ח בכרטיס אשראי[^\n]*?ספרות\s*' + MONEY + r'\s*נוכה סכום של', raw),
                              payment_date=as_date(capture(r'נוכה סכום של *' + day + r'-ב', raw)),
                              evidence='Page 1 · amount due, current charge breakdown and previous card payment')
    if vendor == '019':
        start, end = ordered_period(day + r' +לבין התאריך *' + day + r'[^\n]*חיובים קבועים מראש', raw)
        return ParsedDocument('invoice', reference=capture(r'^חשבונית מס\s*\n *(\d{6,}) *$', raw),
                              issue_date=as_date(capture(day + r' *: *תאריך *$', raw)),
                              period_start=start, period_end=end,
                              billed=money(r'^ *₪ *' + MONEY + r' *סה"כ *$', raw),
                              evidence='Page 1 · invoice total including VAT')
    if vendor == 'icon-fitness':
        return ParsedDocument('unsupported layout')
    if vendor == 'ituran':
        amount = money(r'^ *' + MONEY + r' *סה"כ לתשלום *$', raw)
        start, end = ordered_period(day + r' +' + day + r'[^\n]*מנוי', raw)
        return ParsedDocument('invoice', reference=capture(r"^מקור\s*(\d{6,})\s*'מס\s*\nחשבונית מס", raw),
                              issue_date=as_date(capture(day + r'\s*:\s*תאריך\s*$', raw)),
                              period_start=start, period_end=end, billed=amount,
                              evidence='Page 1 · total scheduled for collection')
    if vendor == 'cellcom':
        amount = money(r'^ *' + MONEY + r' *\n *סה"כ לתשלום בש"ח כולל מע"מ *$', raw)
        start, end = ordered_period(date_pair, raw)
        return ParsedDocument('statement', reference=capture(r'(\d{6,})\s*:\s*(?:מספר חשבון|חשבון מספר)', raw),
                              account=capture(r'(\d{6,})\s*:\s*מספר לקוח', raw),
                              issue_date=as_date(capture(day + r'\s*:\s*תאריך החשבון', raw)),
                              period_start=start, period_end=end, billed=amount, due=amount,
                              evidence='Page 1 · statement total including VAT', service=service)
    if vendor == 'iec':
        amount = money(MONEY + r' \(ח"ש\) לתשלום כ"סה\b', ' '.join(ordered.split()))
        account = capture(r'(\d{6,})\s*:?\s*מספר חשבון חוזה', raw)
        if 'שולם על ידי' in raw:
            start, end = ordered_period(date_pair, raw)
            return ParsedDocument('receipt', reference=capture(r'^(\d{6,})[^\n]*מספר קבלה', raw),
                                  related_invoice=capture(date_pair.replace(day, DATE) + r' +(\d{6,}) מספר חשבונית', raw),
                                  account=account, period_start=start, period_end=end, paid=amount,
                                  payment_date=as_date(capture(r'^' + day + r'(?=הו)', raw)),
                                  evidence='Page 1 · payment receipt total')
        start, end = ordered_period(day + r'[^\S\n]*עד[^\S\n]*' + day, raw)
        return ParsedDocument('invoice', reference=capture(r'^(\d{4}-\d{6,})[^\n]*חשבונית מס/קבלה', raw),
                              account=account, period_start=start, period_end=end, billed=amount,
                              issue_date=as_date(capture(r'תאריך עריכת החשבון\s*' + day, raw)),
                              evidence='Page 1 · invoice total')
    if vendor == 'mei-avivim':
        due = money(r'₪\s*' + MONEY + r'\s*\(מ"מע כולל\) לתשלום הסכום', ordered)
        if due is None:
            due = money(r'משולם בהו"ק\s*' + MONEY, raw)
        reference = capture(r"(\d{6,})\s*מס' שובר", raw)
        property_id = capture(r"(\d{5,})\s*מס' הנכס", raw)
        issue_date = as_date(capture(day + r'\s*תאריך עריכת החשבון', raw))
        # The redesigned PDF draws the header labels as graphics. Its text
        # layer emits the header values in a fixed order under the DB marker.
        header = re.match(
            r'[ \t]*DB-[A-Z0-9-]+\s*\n\d{1,2}/20\d{2}\n'
            + day + r'[ \t]*\n[ \t]*-[ \t]*\n' + day + r'\n(?P<issued>' + DATE + r')'
            + r'\n\d{2,3}\n\d{6,12}\n\d{6,12}\n(?P<voucher>\d{6,12})\n'
              r'[^\n]+\n[^\n]+\n[^\n]+\n[^\n]+\n[^\n]*\d[^\n]*\n(?P<property>\d{5,12})\n\d+\n\d+\n',
            raw,
        )
        if header:
            issue_date = issue_date or as_date(header['issued'])
            reference = reference or header['voucher']
            property_id = property_id or header['property']
            start, end = ordered_period(date_pair, f'{header[1]} - {header[2]}')
        else:
            start, end = ordered_period(date_pair, ordered)
        return ParsedDocument('statement', reference=reference,
                              account=property_id, property_id=property_id, issue_date=issue_date,
                              period_start=start, period_end=end, due=due,
                              paid=money(r'שולם בהרשאה לחיוב אשראי סכום של\s*' + MONEY, raw),
                              payment_date=as_date(capture(r'^ *בתאריך *' + day, raw)),
                              evidence='Page 1 · current amount due and separately recorded card payment')
    raise ValueError(f'Unsupported vendor: {vendor}')


def parse_arnona_portal(raw: str, ordered: str, day: str, date_pair: str) -> ParsedDocument:
    start, end = ordered_period(date_pair + r'[ \t]+לתקופה ארנונה חשבון', ordered)
    due = money(r'^[ \t]*' + MONEY + r'[ \t]+לתשלום[ \t]+ח"בש לתשלום הכל-סך', ordered)
    charges = re.findall(r'^[ \t]*' + MONEY + r'[ \t]+\d{1,3}[ \t]+'
                         + DATE + r'-' + DATE + r'[ \t]+[^\n]+', ordered, re.M)
    subtotal = sum(int(Decimal(value.replace(',', '')) * 100) for value in charges)
    return ParsedDocument(
        'statement',
        reference=capture(r'(?<!\d)(\d{6,12})[ \t]+השובר מספר', ordered),
        account=capture(r'(?<!\d)(\d{6,12})[ \t]+הלקוח חשבון מספר', ordered),
        property_id=capture(r'(?<!\d)(\d{6,12})[ \t]+הנכס מספר', ordered),
        issue_date=as_date(capture(day + r'[ \t]+החשבון עריכת תאריך', ordered)),
        period_start=start, period_end=end,
        billed=due if charges and subtotal == due else None, due=due,
        paid=money(r'ש"ח בכרטיס אשראי[^\n]*?ספרות\s*' + MONEY + r'\s*נוכה סכום של', raw),
        payment_date=as_date(capture(r'נוכה סכום של[ \t]*-' + day + r'ב', raw)),
        evidence='Page 1 · amount due, current charge breakdown and previous card payment',
    )


def parse_icon_scan(pymupdf, page, tessdata):
    """Read the numeric fields in the known Icon invoice layout and verify its VAT totals."""
    try:
        tessdata = pymupdf.get_tessdata(tessdata)
        if not (Path(tessdata) / 'eng.traineddata').is_file():
            return ParsedDocument('ocr unavailable')
        clip = pymupdf.Rect(0, 0, page.rect.width, page.rect.height / 2)
        pixmap = page.get_pixmap(dpi=320, clip=clip)
        result = pixmap.pdfocr_tobytes(language='eng', tessdata=tessdata)
        with pymupdf.open(stream=result, filetype='pdf') as doc:
            ocr_page = doc[0]
            words = [(x / ocr_page.rect.width, y / ocr_page.rect.height / 2, word.strip('()[]|'))
                     for x, y, _, _, word, *_ in ocr_page.get_text('words')]
    except (RuntimeError, OSError):
        return ParsedDocument('ocr unavailable')

    def field(left, right, top, bottom, pattern):
        candidates = {word for x, y, word in words if left <= x <= right and top <= y <= bottom
                      and re.fullmatch(pattern, word)}
        return candidates.pop() if len(candidates) == 1 else None

    reference = field(.56, .65, .105, .125, r'\d{8}')
    issued = as_date(field(.015, .08, .175, .195, DATE))
    net = field(.055, .125, .396, .415, MONEY)
    vat = field(.055, .125, .416, .433, MONEY)
    total = field(.055, .125, .438, .462, MONEY)
    if not all((reference, issued, net, vat, total)):
        return ParsedDocument('unsupported layout')
    pre_tax, tax, gross = (Decimal(value.replace(',', '')) for value in (net, vat, total))
    if pre_tax + tax != gross:
        return ParsedDocument('unsupported layout')
    return ParsedDocument('invoice', reference=reference, issue_date=issued, billed=int(gross * 100),
                          evidence='Page 1 · local OCR of the VAT-inclusive total, checked against net amount and VAT')
