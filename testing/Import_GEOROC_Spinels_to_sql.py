import re
import sys
import time
import sqlite3
import datetime
from collections import defaultdict

import numpy as np
import pandas as pd
import openpyxl

"""
Convert the GEOROC precompiled spinel export (2024-12-SGFTFN_SPINELS_GEOROC_COMPILED_EXPORT.xlsx) into a
GeoCORK database. Modeled on Import_Puetz2024_to_sql.py.

Before running:
 1. Add the tuples in GeoCORK_static_additions_GEOROC.py to SQLUtils.geochemical_analytes,
    SQLUtils.geochemical_analyte_classes and units.AnalyticalUnits.
 2. Open GeoCORK and create a new blank database file, e.g. GEOROC_Spinels_2024-12.db.
 3. python Import_GEOROC_Spinels_to_sql.py <export.xlsx> <blank.db>

Nothing is written unless every step succeeds: the import runs in one transaction and rolls back on any error.

How GEOROC maps to GeoCORK (one source row = one spot analysis):
    CITATION + References sheet   -> "References" (parsed; full GEOROC string kept in ReferenceDescription)
    SAMPLE NAME (+ citation and all sample-level fields) -> Samples, one Aliquot per sample
    LATITUDE/LONGITUDE/ELEVATION  -> GPSLocations (min/max midpoint; elevation half-range as GPSElevError)
    DRILLING DEPTH                -> Samples.HeightDepth / HeightDepthError (m)
    LOCATION ('A / B / C')        -> Regions tree, sample linked to every level
    TECTONIC SETTING              -> Settings
    LAND/SEA, ALTERATION, ROCK TEXTURE -> SampleContexts under 'Sampling environment', 'Alteration', 'Rock texture'
    ROCK NAME                     -> RockTypes ('LHERZOLITE, XENOLITH' is a child of 'LHERZOLITE'); 'NOT GIVEN' skipped
    AGE(KA), AGE(MA)              -> SampleAges
    MINERAL                       -> GrainCompositions and SpotCompositions
    CRYSTAL, PRIMARY/SECONDARY    -> GrainContexts under 'Crystal type' and 'Primary/secondary'
    GRAIN SIZE                    -> GrainDescription
    SPOT                          -> Spots.SpotName (generated '#n' when blank)
    RIM/CORE                      -> SpotContexts
    U-Pb ages and U/Pb ratios     -> UPbAnalyses on the same spot (with that row's U, Th, Pb ppm and Pb ratios)
    every other analytical column -> GeoChemicalAnalysisValues (analyte + unit), one row per value
Text that has no structured home (original sample names, min/max ranges, location comments, source row)
goes in the matching *Description column as 'GEOROC <field>: <value>' entries separated by ' | '.
"""

DATA_FILE = '/Users/jarrodburges/Downloads/GEOROC-GEOCORK/2024-12-SGFTFN_SPINELS_GEOROC_COMPILED_EXPORT.xlsx'
DB_FILE = '/Users/jarrodburges/Downloads/GEOROC-GEOCORK/GEOROC_Spinels_2024-12.db'
SOURCE_LABEL = 'GEOROC 2024-12 spinel compilation'
MULTI_VALUE_SEPARATOR = '\\'   # GEOROC joins several values in one cell as 'a \ b'
DESC_SEP = ' | '

KEY_COLUMNS = ['CITATION', 'SAMPLE NAME']
SAMPLE_COLUMNS = ['TECTONIC SETTING', 'LOCATION', 'LOCATION COMMENT', 'LATITUDE (MIN.)', 'LATITUDE (MAX.)',
                  'LONGITUDE (MIN.)', 'LONGITUDE (MAX.)', 'LAND/SEA (SAMPLING)', 'ELEVATION (MIN.)',
                  'ELEVATION (MAX.)', 'ROCK NAME', 'ROCK TEXTURE', 'DRILLING DEPTH (MIN.)', 'DRILLING DEPTH (MAX.)',
                  'ALTERATION', 'AGE(KA)', 'AGE(MA)']
SPOT_COLUMNS = ['MINERAL', 'SPOT', 'CRYSTAL', 'RIM/CORE (MINERAL GRAINS)', 'GRAIN SIZE', 'PRIMARY/SECONDARY']
SAMPLE_AGE_COLUMNS = {'AGE(KA)': 'ka', 'AGE(MA)': 'Ma'}
ROCK_NAME_NONE = 'NOT GIVEN'

# GEOROC unit text -> GeoCORK AnalyticalUnitAbbreviation
UNIT_MAP = {'WT%': 'wt%', 'PPM': 'ppm', 'PPB': 'ppb', 'PPT': 'ppt', 'PPQ': 'ppq', 'MOL/G': 'mol/g',
            'AT/G': 'atoms/g', 'CCMSTP/G': 'ccSTP/g', 'DPM/G': 'dpm/g', 'BQ/KG': 'Bq/kg', 'MOL%': 'mol%'}
RATIO_UNIT, DELTA_UNIT, EPSILON_UNIT = 'ratio', 'δ‰', 'ε'

# Columns whose analyte cannot be derived from the header pattern: column -> (analyte abbreviation, unit)
EXPLICIT_ANALYTES = {
    'EPSILON_ND': ('E_Nd', EPSILON_UNIT),
    'EPSILON_ND_INI': ('E_Nd(T)', EPSILON_UNIT),
    'EPSILON_SR_INI': ('E_Sr(T)', EPSILON_UNIT),
    'HE3_HE4(R/R(A))': ('He3/He4(R/Ra)', RATIO_UNIT),
    'PB210_TH230_ACT': ('Pb210/Th230_ACTIVITY', RATIO_UNIT),
    'RA226_TH230_ACT': ('Ra226/Th230/ACTIVITY', RATIO_UNIT),
    'TH230_TH232_ACT': ('Th230/Th232_ACTIVITY', RATIO_UNIT),
    'TH230_U238_ACT': ('Th230_U238_ACTIVITY', RATIO_UNIT),
    'U234_U238_ACT': ('U234/U238_ACTIVITY', RATIO_UNIT),
    'U238_TH230_ACT': ('U238/Th230_ACTIVITY', RATIO_UNIT),
    'U238_TH232_ACT': ('U238/Th232_ACTIVITY', RATIO_UNIT),
    'U238_U234_ACT': ('U238/U234_ACTIVITY', RATIO_UNIT),
    'RA226_ACT(DPM/G)': ('Ra226_ACTIVITY', 'dpm/g'),
    'RA226_ACT(BQ/KG)': ('Ra226_ACTIVITY', 'Bq/kg'),
    'TH230_ACT(DPM/G)': ('Th230_ACTIVITY', 'dpm/g'),
    'D98_95MO(VS NIST3134)': ('DELTA_Mo98', DELTA_UNIT),
    'DD(PER MIL)': ('DELTA_D', DELTA_UNIT),
    'DD(VS VSMOW)': ('DELTA_D', DELTA_UNIT),
}

# U-Pb geochronology goes to the UPbAnalyses leaf, not GeoChemicalAnalysisValues.
# A row with any UPB_COLUMNS value gets a UPbAnalyses record on the same spot. In those rows only, the
# UPB_COMPANION_COLUMNS values (U/Pb/Th concentrations, Pb isotope ratios) are stored on that record too;
# in every other row they stay geochemical values.
UPB_COLUMNS = {
    'AGE_PB207_PB206(MA)': '207Pb/206PbAge',
    'AGE_PB207_U235(MA)': '207Pb/235UAge',
    'AGE_PB206_U238(MA)': '206Pb/238UAge',
    'PB206_U238': '206Pb/238U',
    'PB207_U235': '207Pb/235U',
}
UPB_AGE_UNIT = 'Ma'
UPB_COMPANION_COLUMNS = {
    'U(PPM)': 'Uppm',
    'TH(PPM)': 'Thppm',
    'PB(PPM)': 'Pbppm',
    'PB207_PB206': '207Pb/206Pb',
    'PB206_PB204': '206Pb/204Pb',
    'PB207_PB204': '207Pb/204Pb',
    'PB208_PB204': '208Pb/204Pb',
    'U238_PB204': '238U/204Pb',
    'U238_TH232': '238U/232Th',
}

# Tree roots used to group flat GEOROC vocabularies
SAMPLE_CONTEXT_ROOTS = {'LAND/SEA (SAMPLING)': 'Sampling environment', 'ALTERATION': 'Alteration',
                        'ROCK TEXTURE': 'Rock texture'}
GRAIN_CONTEXT_ROOTS = {'CRYSTAL': 'Crystal type', 'PRIMARY/SECONDARY': 'Primary/secondary'}
CONTEXT_REFERENCE_ROOT = 'Delta reference standard'
CONTEXT_MULTI_VALUE = 'Multiple values in one GEOROC cell'
CONTEXT_DUPLICATE_ROW = 'Duplicate row in GEOROC export'


class ImportError_(Exception):
    """Raised for any condition that should stop the import and roll back."""


# --------------------------------------------------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------------------------------------------------
def strip_strings(x):
    """Remove leading/trailing white space from strings; return other types unchanged."""
    if isinstance(x, str):
        x = x.strip()
        return x if x != '' else np.nan
    return x


def is_blank(x) -> bool:
    return x is None or (isinstance(x, float) and np.isnan(x)) or (isinstance(x, str) and x == '') or x is pd.NaT


def split_values(x) -> list:
    """
    Return the numeric value(s) in a GEOROC cell. 'a \\ b' cells give several values, in order.
    :param x: Cell value.
    :return: List of floats (empty for a blank cell).
    """
    if is_blank(x):
        return []
    if isinstance(x, str):
        parts = [p.strip() for p in x.split(MULTI_VALUE_SEPARATOR)]
        try:
            return [float(p) for p in parts]
        except ValueError:
            raise ImportError_(f'Non-numeric analytical value: {x!r}')
    return [float(x)]


def describe(pairs) -> str | None:
    """Join ('field', value) pairs into a 'GEOROC field: value | ...' description, skipping blanks."""
    parts = [f'GEOROC {k}: {v}' for k, v in pairs if not is_blank(v)]
    return DESC_SEP.join(parts) if parts else None


def fmt_num(x) -> str:
    """Shortest exact text form of a float (repr round-trips exactly)."""
    if isinstance(x, float) and x.is_integer():
        return str(int(x))
    return repr(x) if isinstance(x, float) else str(x)


def range_mid(lo, hi):
    """
    Collapse a GEOROC min/max pair to (value, half_range, note).
    note is set when the pair cannot be rebuilt exactly from value +/- half_range.
    """
    lo_blank, hi_blank = is_blank(lo), is_blank(hi)
    if lo_blank and hi_blank:
        return None, None, None
    if lo_blank or hi_blank:
        v = hi if lo_blank else lo
        return float(v), None, f'{"max" if lo_blank else "min"} only {fmt_num(float(v))}'
    lo, hi = float(lo), float(hi)
    if lo == hi:
        return lo, None, None
    return (lo + hi) / 2, abs(hi - lo) / 2, f'{fmt_num(lo)} to {fmt_num(hi)}'


EXCEL_DATE_TOKENS = [('yyyy', '%Y'), ('yy', '%y'), ('mmmm', '%B'), ('mmm', '%b'), ('mm', '%m'), ('dd', '%d')]


def excel_date_text(value: datetime.datetime, number_format: str) -> str:
    """Render a date the way Excel displays it for simple number formats (d, dd, m, mm, mmm, yy, yyyy)."""
    fmt = number_format.split(';')[0]
    fmt = re.sub(r'\[.*?\]', '', fmt).replace('\\', '').replace('"', '')
    out, i = '', 0
    while i < len(fmt):
        for token, code in EXCEL_DATE_TOKENS:
            if fmt.startswith(token, i):
                out += value.strftime(code)
                i += len(token)
                break
        else:
            if fmt[i] == 'd':
                out += str(value.day); i += 1
            elif fmt[i] == 'm':
                out += str(value.month); i += 1
            else:
                out += fmt[i]; i += 1
    return out


def get_static_columns(table_name, conn) -> list:
    """Columns in a table that are not generated (as in the Puetz importer)."""
    cursor = conn.execute(f'PRAGMA table_xinfo("{table_name}")')
    return [column[1] for column in cursor.fetchall() if column[6] == 0]


def insert_rows(conn, table: str, rows: list[dict]):
    """
    Insert dict rows into a table with executemany. Columns are checked against the table schema so a typo
    stops the import instead of silently dropping data.
    """
    if not rows:
        return
    columns = list(rows[0].keys())
    static = set(get_static_columns(table, conn))
    unknown = [c for c in columns if c not in static]
    if unknown:
        raise ImportError_(f'Columns {unknown} are not in table {table}')
    col_sql = ', '.join(f'"{c}"' for c in columns)
    placeholders = ', '.join('?' for _ in columns)
    data = [tuple(None if is_blank(r.get(c)) else r.get(c) for c in columns) for r in rows]
    conn.executemany(f'INSERT INTO "{table}" ({col_sql}) VALUES ({placeholders})', data)
    print(f'  {table}: {len(rows)} rows')


def nocase_lookup(conn, table: str, id_col: str, key_col: str) -> dict:
    """Map lower(key) -> id for a static lookup table."""
    return {str(k).lower(): i for i, k in conn.execute(f'SELECT "{id_col}", "{key_col}" FROM "{table}"')}


class TreeBuilder:
    """
    Builds a GeoCORK tree table (ID, ParentID, ParentRow, Name) from name paths.
    Tree names must be unique ignoring case, so a name used under more than one parent becomes
    'NAME (PARENT)', then 'NAME (FULL / PARENT / PATH)'.
    """

    def __init__(self, label: str):
        self.label = label
        self.paths = set()

    def add(self, path: tuple):
        path = tuple(p for p in path if not is_blank(p))
        for i in range(1, len(path) + 1):
            self.paths.add(path[:i])

    def build(self, start_id: int = 1):
        by_leaf = defaultdict(list)
        for p in self.paths:
            by_leaf[p[-1].lower()].append(p)
        names = {}
        for leaf, paths in by_leaf.items():
            if len(paths) == 1:
                names[paths[0]] = paths[0][-1]
                continue
            for p in paths:
                names[p] = f'{p[-1]} ({p[-2]})' if len(p) > 1 else p[-1]
        # Second pass for collisions that remain (or that the suffix created)
        counts = defaultdict(int)
        for n in names.values():
            counts[n.lower()] += 1
        for p, n in list(names.items()):
            if counts[n.lower()] > 1 and len(p) > 1:
                names[p] = f'{p[-1]} ({" / ".join(p[:-1])})'
        final = defaultdict(list)
        for p, n in names.items():
            final[n.lower()].append(p)
        clashes = {k: v for k, v in final.items() if len(v) > 1}
        if clashes:
            raise ImportError_(f'{self.label}: names still not unique after disambiguation: {list(clashes)[:10]}')

        ids, rows = {}, []
        children = defaultdict(list)
        for p in self.paths:
            children[p[:-1]].append(p)
        next_id = start_id

        def walk(parent):
            nonlocal next_id
            for row, p in enumerate(sorted(children.get(parent, []), key=lambda q: names[q].casefold())):
                ids[p] = next_id
                rows.append({'id': next_id, 'parent': ids.get(parent), 'row': row, 'name': names[p],
                             'renamed': names[p] != p[-1], 'path': p})
                next_id += 1
                walk(p)
        walk(())
        return ids, rows


def tree_rows(rows, prefix: str, id_col: str, parent_col: str, row_col: str, name_col: str, desc_col: str):
    """Convert TreeBuilder rows into insert dicts; renamed nodes keep their source path in the description."""
    out = []
    for r in rows:
        out.append({id_col: r['id'], parent_col: r['parent'], row_col: r['row'], name_col: r['name'],
                    desc_col: describe([(f'{prefix} path', ' / '.join(r['path']))]) if r['renamed'] else None})
    return out


# --------------------------------------------------------------------------------------------------------------------
# Column classification
# --------------------------------------------------------------------------------------------------------------------
RE_CONC = re.compile(r'^([A-Z][A-Z0-9]*)\(([A-Z%/]+)\)$')
RE_RATIO = re.compile(r'^([A-Z]+)(\d+)_([A-Z]+)(\d+)(_INI)?$')
RE_DELTA = re.compile(r'^D(\d+)([A-Z]+)\((PER MIL|VS .+)\)$')
RE_ENDMEMBER = re.compile(r'^([A-Z-]+)\(MOL%\)$')


def classify_column(col: str):
    """
    Return (analyte_abbreviation_guess, unit_abbreviation, reference_standard_or_None) for an analytical column.
    Analyte abbreviations are matched against GeoChemicalAnalytes ignoring case.
    """
    if col in EXPLICIT_ANALYTES:
        analyte, unit = EXPLICIT_ANALYTES[col]
        m = re.search(r'\(VS (.+)\)$', col)
        return analyte, unit, (m.group(1) if m else None)
    m = RE_DELTA.match(col)
    if m:
        mass, element, ref = m.groups()
        return f'DELTA_{element.title()}{mass}', DELTA_UNIT, (ref[3:] if ref.startswith('VS ') else None)
    m = RE_ENDMEMBER.match(col)
    if m:
        return f'{m.group(1).title()}[EM]', 'mol%', None
    m = RE_RATIO.match(col)
    if m:
        e1, m1, e2, m2, ini = m.groups()
        return f'{e1.title()}{m1}/{e2.title()}{m2}{"(I)" if ini else ""}', RATIO_UNIT, None
    m = RE_CONC.match(col)
    if m and m.group(2) in UNIT_MAP:
        return m.group(1), UNIT_MAP[m.group(2)], None
    return None


def build_column_map(columns, conn) -> list[dict]:
    """
    Classify every analytical column and resolve analyte/unit IDs. Stops if any column is unclassified or any
    analyte/unit is missing from the static tables, so no data is silently dropped.
    """
    analytes = nocase_lookup(conn, 'GeoChemicalAnalytes', 'GeoChemAnalyteID', 'GeoChemAnalyteAbbreviation')
    analyte_names = {i: (a, n) for i, a, n in conn.execute(
        'SELECT GeoChemAnalyteID, GeoChemAnalyteAbbreviation, GeoChemAnalyteName FROM GeoChemicalAnalytes')}
    units = nocase_lookup(conn, 'AnalyticalUnits', 'AnalyticalUnitID', 'AnalyticalUnitAbbreviation')
    out, unclassified, missing_analytes, missing_units = [], [], set(), set()
    for col in columns:
        c = classify_column(col)
        if c is None:
            unclassified.append(col)
            continue
        analyte, unit, ref = c
        a_id, u_id = analytes.get(analyte.lower()), units.get(unit.lower())
        if a_id is None:
            missing_analytes.add(analyte)
        if u_id is None:
            missing_units.add(unit)
        out.append({'column': col, 'analyte_id': a_id, 'unit_id': u_id, 'unit': unit, 'reference': ref,
                    'analyte': analyte_names.get(a_id, (analyte, None))[0],
                    'analyte_name': analyte_names.get(a_id, (None, None))[1]})
    problems = []
    if unclassified:
        problems.append(f'Unclassified columns: {unclassified}')
    if missing_analytes:
        problems.append(f'Analytes missing from GeoChemicalAnalytes: {sorted(missing_analytes)}')
    if missing_units:
        problems.append(f'Units missing from AnalyticalUnits: {sorted(missing_units)}')
    if problems:
        raise ImportError_('\n'.join(problems) + '\nAdd the tuples in GeoCORK_static_additions_GEOROC.py to the '
                           'static lists and create a new blank database.')
    return out


# --------------------------------------------------------------------------------------------------------------------
# Loading
# --------------------------------------------------------------------------------------------------------------------
def load_data(data_file: str):
    """Read both sheets. SPOT cells that Excel stored as dates are rendered as displayed and flagged."""
    start = time.time()
    wb = openpyxl.load_workbook(data_file, read_only=True)
    data_sheet, ref_sheet = wb.sheetnames[0], wb.sheetnames[1]
    ws = wb[data_sheet]
    header = next(ws.iter_rows(min_row=1, max_row=1, values_only=True))
    spot_col = header.index('SPOT') + 1
    spot_dates = {}
    for i, row in enumerate(ws.iter_rows(min_row=2, min_col=spot_col, max_col=spot_col)):
        cell = row[0]
        if isinstance(cell.value, datetime.datetime):
            spot_dates[i] = (excel_date_text(cell.value, cell.number_format), cell.value)
    wb.close()

    df = pd.read_excel(data_file, sheet_name=data_sheet, engine='openpyxl',
                       dtype={'SAMPLE NAME': object, 'CITATION': object})
    ref_df = pd.read_excel(data_file, sheet_name=ref_sheet, engine='openpyxl', header=0)
    df = df.map(strip_strings)
    df['_row'] = np.arange(len(df)) + 2   # Excel row number in the source sheet
    df['_spot_date'] = [spot_dates.get(i) for i in range(len(df))]
    print(f'Loaded {len(df)} rows x {len(header)} columns and {len(ref_df)} references in '
          f'{time.time() - start:.1f} s ({len(spot_dates)} SPOT cells stored as dates)')
    return df, ref_df


def spot_label(x, spot_date) -> str | None:
    """Text form of a SPOT cell."""
    if spot_date is not None:
        return spot_date[0]
    if is_blank(x):
        return None
    if isinstance(x, float) and x.is_integer():
        return str(int(x))
    return str(x)


# --------------------------------------------------------------------------------------------------------------------
# References
# --------------------------------------------------------------------------------------------------------------------
RE_REF_ID = re.compile(r'^\[(\d+)\]\s*(.*)$', re.S)
RE_REF_BODY = re.compile(r'^(?P<authors>.*?):\s{2,}(?P<title>.*?)\s{3,}(?P<source>.*?)\s*\[(?P<year>\d{4})\]'
                         r'\s*(?P<pages>.*?)\s*(?:doi:\s*(?P<doi>\S+))?\s*$', re.S)
RE_REF_NO_AUTHORS = re.compile(r'^(?P<title>.*?)\s{3,}(?P<source>.*?)\s*\[(?P<year>\d{4})\]'
                               r'\s*(?P<pages>.*?)\s*(?:doi:\s*(?P<doi>\S+))?\s*$', re.S)
RE_CITATION = re.compile(r'^\[(\d+)\]\s*(?:(.*?)\s*\((\d{4})\))?\s*$')   # some citations are only '[id]'


def parse_references(ref_df: pd.DataFrame, citations: pd.Series) -> tuple[list[dict], dict, dict]:
    """
    Parse the GEOROC References sheet. Returns insert rows, {GEOROC id: ReferenceID} and
    {GEOROC id: 'AUTHOR, YEAR'} for sample-name disambiguation.
    """
    rows, ref_ids, short, raw_by_id = [], {}, {}, {}
    raw_list = [strip_strings(v) for v in ref_df.iloc[:, 0].tolist()]
    seen_keys = set()
    for raw in raw_list:
        if is_blank(raw):
            continue
        m = RE_REF_ID.match(raw)
        if not m:
            raise ImportError_(f'Reference without a [GEOROC id]: {raw[:80]}')
        georoc_id, body = int(m.group(1)), m.group(2)
        if georoc_id in ref_ids:
            raise ImportError_(f'Duplicate GEOROC reference id {georoc_id}')
        b = RE_REF_BODY.match(body)
        if not b and not re.match(r'^[^:]*?:\s{2,}', body):
            b = RE_REF_NO_AUTHORS.match(body)   # a few GEOROC references list no authors
        if b:
            authors = b.group('authors').strip() if 'authors' in b.groupdict() else None
            title = re.sub(r'\s{2,}', ' ', b.group('title').strip())
            source = re.sub(r'\s{2,}', ' ', ' '.join(x for x in [b.group('source').strip(), b.group('pages').strip()] if x))
            year, doi = int(b.group('year')), b.group('doi')
        else:   # keep what can be trusted; the full string is always in the description
            authors, title, source, doi = None, None, None, None
            y = re.search(r'\[(\d{4})\]', body)
            year = int(y.group(1)) if y else None
            d = re.search(r'doi:\s*(\S+)', body)
            doi = d.group(1) if d else None
        key = (authors, year, title, source, doi)
        if all(k is not None for k in key) and key in seen_keys:
            # UNIQUE(Authors, Year, Title, Source, DOI): keep both, tag the second with its GEOROC id
            source = f'{source} [GEOROC {georoc_id}]'
        seen_keys.add((authors, year, title, source, doi))
        ref_id = len(rows) + 1
        ref_ids[georoc_id] = ref_id
        raw_by_id[georoc_id] = raw
        rows.append({'ReferenceID': ref_id, 'Authors': authors, 'Year': year, 'Title': title, 'Source': source,
                     'DOI': doi, 'ReferenceDescription': describe([('reference', raw)])})
    for c in citations.dropna().unique():
        m = RE_CITATION.match(c)
        if not m:
            raise ImportError_(f'Unrecognised CITATION format: {c!r}')
        gid = int(m.group(1))
        if gid not in ref_ids:
            raise ImportError_(f'CITATION {c!r} has no entry in the References sheet')
        if m.group(2):
            short[gid] = f'{m.group(2)}, {m.group(3)}'
        else:   # no author in the citation: fall back to the year from the References sheet
            year = rows[ref_ids[gid] - 1]['Year']
            short[gid] = f'GEOROC {gid}' + (f', {year}' if year else '')
    for c in citations.dropna().unique():   # keep the exact CITATION text too
        gid = int(RE_CITATION.match(c).group(1))
        rows[ref_ids[gid] - 1]['ReferenceDescription'] = describe([('citation', c), ('reference', raw_by_id[gid])])
    unused = set(ref_ids) - set(short)
    if unused:
        print(f'  Note: {len(unused)} references in the References sheet are not cited by any row (kept)')
    return rows, ref_ids, short


# --------------------------------------------------------------------------------------------------------------------
# Main import
# --------------------------------------------------------------------------------------------------------------------
def GEOROC_importer(data_file: str = DATA_FILE, db: str = DB_FILE, mapping_report: str | None = None):
    """
    Import the GEOROC spinel export into a blank GeoCORK database.
    :param data_file: Path to the GEOROC .xlsx export.
    :param db: Path to a blank database created by GeoCORK (with the static additions in place).
    :param mapping_report: Optional CSV path for the column -> analyte/unit audit table.
    :return: True on success, False on failure (database unchanged).
    """
    total_start = time.time()
    conn = sqlite3.connect(db)
    conn.execute('PRAGMA foreign_keys = ON')
    try:
        _check_blank(conn)
        df, ref_df = load_data(data_file)
        analytical_columns = [c for c in df.columns if c not in KEY_COLUMNS + SAMPLE_COLUMNS + SPOT_COLUMNS
                              and c not in UPB_COLUMNS and not c.startswith('_')]
        missing = [c for c in KEY_COLUMNS + SAMPLE_COLUMNS + SPOT_COLUMNS if c not in df.columns]
        missing += [c for c in UPB_COMPANION_COLUMNS if c not in analytical_columns]
        if missing:
            raise ImportError_(f'Expected columns not found: {missing}')
        column_map = build_column_map(analytical_columns, conn)
        if mapping_report:
            counts = df[analytical_columns].notna().sum()
            pd.DataFrame([{**{k: v for k, v in m.items() if k not in ('analyte_id', 'unit_id')},
                           'cells': int(counts[m['column']])} for m in column_map]).to_csv(mapping_report, index=False)
            print(f'Wrote column mapping report to {mapping_report}')

        conn.execute('BEGIN')
        _import_all(conn, df, ref_df, column_map)
        conn.commit()
        print(f'Import finished in {time.time() - total_start:.1f} s')
        return True
    except (ImportError_, sqlite3.Error) as e:
        conn.rollback()
        print(f'Import stopped, database unchanged:\n{e}')
        return False
    finally:
        conn.close()


def _check_blank(conn):
    """Refuse to import into a database that already holds user data (IDs are assigned explicitly)."""
    for table in ['References', 'Samples', 'Aliquots', 'Spots', 'Grains', 'GeoChemicalAnalyses', 'UPbAnalyses',
                  'UPbAnalysisContexts', 'Regions',
                  'RockTypes', 'Settings', 'SampleContexts', 'GPSLocations', 'SampleAges', 'SpotContexts',
                  'GrainContexts', 'GeoChemicalAnalysisContexts', 'SpotCompositions', 'GrainCompositions']:
        n = conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
        if n:
            raise ImportError_(f'Table {table} already has {n} rows; use a new blank GeoCORK database')
    for table in ['GeoChemicalAnalytes', 'AnalyticalUnits', 'AgeUnits', 'DistanceUnits', 'GPSFormats']:
        if conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0] == 0:
            raise ImportError_(f'Static table {table} is empty; create the database from GeoCORK first')


def safe_name(column: str) -> str:
    """Identifier-safe name for a source column, used for itertuples attribute access."""
    return 'x' + re.sub(r'\W+', '_', column).strip('_').lower()


def _import_all(conn, df: pd.DataFrame, ref_df: pd.DataFrame, column_map: list[dict]):
    age_units = nocase_lookup(conn, 'AgeUnits', 'AgeUnitID', 'AgeUnitAbbreviation')
    distance_units = nocase_lookup(conn, 'DistanceUnits', 'DistanceUnitID', 'DistanceUnitAbbreviation')
    gps_formats = nocase_lookup(conn, 'GPSFormats', 'GPSFormatID', 'GPSFormatAbbreviation')
    meters, dd_format = distance_units['m'], gps_formats['dd +/-']
    F = {c: safe_name(c) for c in KEY_COLUMNS + SAMPLE_COLUMNS + SPOT_COLUMNS}

    # Metadata frame with identifier-safe column names (analytical columns stay in df)
    meta = df[KEY_COLUMNS + SAMPLE_COLUMNS + SPOT_COLUMNS].rename(columns=F)
    meta['row'] = df['_row'].to_numpy()
    meta['spot_date'] = df['_spot_date'].to_numpy()

    # ---------------- References
    print('Importing references')
    ref_rows, ref_ids, ref_short = parse_references(ref_df, df['CITATION'])
    insert_rows(conn, 'References', ref_rows)
    meta['georoc_ref'] = df['CITATION'].map(lambda c: int(RE_CITATION.match(c).group(1))).to_numpy()

    # ---------------- Samples: one per distinct citation + name + sample-level fields
    print('Building samples')
    key_cols = [F[c] for c in KEY_COLUMNS + SAMPLE_COLUMNS]
    keys = meta[key_cols].astype(object).where(meta[key_cols].notna(), None)
    sample_index = {}
    meta['sample'] = [sample_index.setdefault(k, len(sample_index))
                      for k in keys.itertuples(index=False, name=None)]
    samples = meta.drop_duplicates('sample').sort_values('sample').reset_index(drop=True)

    # Variants: same citation + name, different sample-level fields -> 'NAME [n]'
    key2 = [F['CITATION'], F['SAMPLE NAME']]
    variant_no = samples.groupby(key2, sort=False).cumcount() + 1
    variant_total = samples.groupby(key2, sort=False)['sample'].transform('size')
    base = samples[F['SAMPLE NAME']].astype(str)
    names = base.where(variant_total == 1, base + ' [' + variant_no.astype(str) + ']')
    # Same name in different references -> 'NAME: AUTHOR, YEAR' (Puetz convention), then '[GEOROC id]'
    dup = names.str.lower().duplicated(keep=False)
    names = names.where(~dup, names + ': ' + samples['georoc_ref'].map(ref_short))
    dup = names.str.lower().duplicated(keep=False)
    names = names.where(~dup, names + ' [GEOROC ' + samples['georoc_ref'].astype(str) + ']')
    if names.str.lower().duplicated().any():
        raise ImportError_(f'Sample names still ambiguous: {names[names.str.lower().duplicated(keep=False)].tolist()[:10]}')
    samples['name'] = names
    samples['SampleID'] = samples['sample'] + 1
    print(f'  {len(samples)} samples ({int((variant_total > 1).sum())} split from conflicting sample-level fields, '
          f'{int((samples["name"] != base).sum())} renamed)')

    def g(t, column):
        return getattr(t, F[column])

    # ---------------- GPS
    print('Importing GPS locations')
    gps_rows, gps_ids, sample_gps, sample_notes = [], {}, {}, defaultdict(list)
    for s in samples.itertuples(index=False):
        sid = s.SampleID
        lat, _, lat_note = range_mid(g(s, 'LATITUDE (MIN.)'), g(s, 'LATITUDE (MAX.)'))
        lon, _, lon_note = range_mid(g(s, 'LONGITUDE (MIN.)'), g(s, 'LONGITUDE (MAX.)'))
        elev, elev_err, elev_note = range_mid(g(s, 'ELEVATION (MIN.)'), g(s, 'ELEVATION (MAX.)'))
        for label, note in [('latitude', lat_note), ('longitude', lon_note), ('elevation', elev_note)]:
            if note:
                sample_notes[sid].append((label, note))
        if lat is None and lon is None and elev is None:
            continue
        key = (lat, lon, elev, elev_err)
        if key not in gps_ids:
            gps_ids[key] = len(gps_rows) + 1
            gps_rows.append({'GPSLocationID': gps_ids[key], 'GPSLatDeg': lat, 'GPSLonDeg': lon,
                             'GPSFormatID': dd_format, 'GPSElev': elev, 'GPSElevError': elev_err,
                             'GPSElevUnitID': meters if elev is not None else None})
        sample_gps[sid] = gps_ids[key]
    insert_rows(conn, 'GPSLocations', gps_rows)

    # ---------------- Sample ages
    print('Importing sample ages')
    age_rows, age_ids, sample_ages = [], {}, defaultdict(list)
    for s in samples.itertuples(index=False):
        for column, unit in SAMPLE_AGE_COLUMNS.items():
            for v in split_values(g(s, column)):
                key = (v, age_units[unit.lower()])
                if key not in age_ids:
                    age_ids[key] = len(age_rows) + 1
                    age_rows.append({'SampleAgeID': age_ids[key], 'DirectAge': v, 'DirectAgeUnitID': key[1]})
                if age_ids[key] not in sample_ages[s.SampleID]:
                    sample_ages[s.SampleID].append(age_ids[key])
    insert_rows(conn, 'SampleAges', age_rows)

    # ---------------- Samples
    print('Importing samples')
    sample_rows = []
    for s in samples.itertuples(index=False):
        sid = s.SampleID
        depth, depth_err, depth_note = range_mid(g(s, 'DRILLING DEPTH (MIN.)'), g(s, 'DRILLING DEPTH (MAX.)'))
        notes = []
        if s.name != str(g(s, 'SAMPLE NAME')):
            notes.append(('sample name', g(s, 'SAMPLE NAME')))
        notes += sample_notes[sid]
        if depth_note:
            notes.append(('drilling depth', depth_note))
        notes.append(('location comment', g(s, 'LOCATION COMMENT')))
        loc = g(s, 'LOCATION')
        if not is_blank(loc) and ' / '.join(x.strip() for x in loc.split(' / ')) != loc:
            notes.append(('location', loc))   # region names are trimmed; keep the exact text
        for column in SAMPLE_AGE_COLUMNS:
            v = split_values(g(s, column))
            if len(v) != len(set(v)):
                notes.append((column, g(s, column)))   # repeated ages can only be linked once
        sample_rows.append({'SampleID': sid, 'SampleName': s.name, 'SampleGPSLocationID': sample_gps.get(sid),
                            'HeightDepth': depth, 'HeightDepthError': depth_err,
                            'HeightDepthUnitID': meters if depth is not None else None,
                            'DefaultSampleAgeID': sample_ages[sid][0] if sample_ages[sid] else None,
                            'SampleDescription': describe(notes)})
    insert_rows(conn, 'Samples', sample_rows)
    insert_rows(conn, 'Samples_SampleAges', [{'SampleID': sid, 'SampleAgeID': a}
                                             for sid, ages in sample_ages.items() for a in ages])

    # Aliquots: one per sample, same name (as in the Puetz importer)
    insert_rows(conn, 'Aliquots', [{'AliquotID': r['SampleID'], 'AliquotParentRow': i, 'AliquotName': r['SampleName'],
                                    'SampleID': r['SampleID']} for i, r in enumerate(sample_rows)])

    # ---------------- Sample tag trees
    print('Importing sample tags')

    def link_tree(label, paths_fn, table, cols, bridge, bridge_col, all_levels=True):
        """paths_fn(sample) -> list of name paths; cols = (id, parent, row, name, description) column names."""
        builder = TreeBuilder(table)
        sample_paths = [(s.SampleID, [tuple(x for x in p if not is_blank(x)) for p in paths_fn(s)])
                        for s in samples.itertuples(index=False)]
        for _, paths in sample_paths:
            for p in paths:
                builder.add(p)
        ids, rows = builder.build()
        insert_rows(conn, table, tree_rows(rows, label, *cols))
        links = set()
        for sid, paths in sample_paths:
            for p in paths:
                for lvl in ([p[:i] for i in range(1, len(p) + 1)] if all_levels else [p]):
                    links.add((sid, ids[lvl]))
        insert_rows(conn, bridge, [{'SampleID': a, bridge_col: b} for a, b in sorted(links)])

    def location_paths(s):
        loc = g(s, 'LOCATION')
        return [] if is_blank(loc) else [tuple(x.strip() for x in loc.split(' / '))]
    link_tree('location', location_paths, 'Regions',
              ('RegionID', 'ParentRegionID', 'RegionParentRow', 'RegionName', 'RegionDescription'),
              'Samples_Regions', 'RegionID')

    def setting_paths(s):
        v = g(s, 'TECTONIC SETTING')
        return [] if is_blank(v) else [(v,)]
    link_tree('tectonic setting', setting_paths, 'Settings',
              ('SettingID', 'ParentSettingID', 'SettingParentRow', 'SettingName', 'SettingDescription'),
              'Samples_Settings', 'SettingID')

    def rock_paths(s):
        rock = g(s, 'ROCK NAME')
        if is_blank(rock) or rock.upper() == ROCK_NAME_NONE:
            return []
        first = rock.split(',')[0].strip()
        return [(first, rock)] if first and first != rock else [(rock,)]
    # Only the full rock name is linked; its parent is implied by the tree
    link_tree('rock name', rock_paths, 'RockTypes',
              ('RockTypeID', 'ParentRockTypeID', 'RockTypeParentRow', 'RockTypeName', 'RockTypeDescription'),
              'Samples_RockTypes', 'RockTypeID', all_levels=False)

    def context_paths(s):
        return [(root, g(s, c)) for c, root in SAMPLE_CONTEXT_ROOTS.items() if not is_blank(g(s, c))]
    link_tree('sample context', context_paths, 'SampleContexts',
              ('SampleContextID', 'ParentSampleContextID', 'SampleContextParentRow', 'SampleContextName',
               'SampleContextDescription'),
              'Samples_SampleContexts', 'SampleContextID', all_levels=False)

    # ---------------- Compositions and spot/grain/analysis tag trees
    print('Importing compositions and spot/grain/analysis tags')
    minerals = sorted(meta[F['MINERAL']].dropna().unique(), key=str.casefold)
    insert_rows(conn, 'GrainCompositions', [{'GrainCompositionID': i + 1, 'GrainCompositionName': m}
                                            for i, m in enumerate(minerals)])
    insert_rows(conn, 'SpotCompositions', [{'SpotCompositionID': i + 1, 'SpotCompositionParentRow': i,
                                            'SpotCompositionName': m} for i, m in enumerate(minerals)])
    mineral_ids = {m: i + 1 for i, m in enumerate(minerals)}

    grain_ctx = TreeBuilder('GrainContexts')
    for c, root in GRAIN_CONTEXT_ROOTS.items():
        for v in meta[F[c]].dropna().unique():
            grain_ctx.add((root, v))
    grain_ctx_ids, grain_ctx_rows = grain_ctx.build()
    insert_rows(conn, 'GrainContexts', tree_rows(grain_ctx_rows, 'grain context', 'GrainContextID',
                                                 'ParentGrainContextID', 'GrainContextParentRow', 'GrainContextName',
                                                 'GrainContextDescription'))

    spot_ctx = TreeBuilder('SpotContexts')
    for v in meta[F['RIM/CORE (MINERAL GRAINS)']].dropna().unique():
        spot_ctx.add((v,))
    spot_ctx_ids, spot_ctx_rows = spot_ctx.build()
    insert_rows(conn, 'SpotContexts', tree_rows(spot_ctx_rows, 'spot context', 'SpotContextID', 'ParentSpotContextID',
                                                'SpotContextParentRow', 'SpotContextName', 'SpotContextDescription'))

    analysis_ctx = TreeBuilder('GeoChemicalAnalysisContexts')
    for root in (SOURCE_LABEL, CONTEXT_MULTI_VALUE, CONTEXT_DUPLICATE_ROW):
        analysis_ctx.add((root,))
    for m in column_map:
        m['context'] = None
        if m['reference']:
            m['context'] = (CONTEXT_REFERENCE_ROOT, f'{m["analyte"]} vs {m["reference"]}')
            analysis_ctx.add(m['context'])
    analysis_ctx_ids, analysis_ctx_rows = analysis_ctx.build()
    insert_rows(conn, 'GeoChemicalAnalysisContexts',
                tree_rows(analysis_ctx_rows, 'analysis context', 'GeoChemAnalysisContextID',
                          'ParentGeoChemAnalysisContextID', 'GeoChemAnalysisContextParentRow',
                          'GeoChemAnalysisContextName', 'GeoChemAnalysisContextDescription'))

    # ---------------- Spots, grains, analyses (one per source row)
    print('Importing spots, grains and analyses')
    sample_names = dict(zip(samples['sample'], samples['name']))
    meta['label'] = [spot_label(x, d) for x, d in zip(meta[F['SPOT']], meta['spot_date'])]
    seq = meta.groupby('sample').cumcount() + 1
    meta['label'] = meta['label'].where(meta['label'].notna(), '#' + seq.astype(str))
    lower_label = meta['label'].str.lower()
    dup_no = meta.groupby(['sample', lower_label]).cumcount()
    dup_total = meta.groupby(['sample', lower_label])['label'].transform('size')
    meta['spot_name'] = meta['label'].where(dup_total == 1, meta['label'] + ' (' + (dup_no + 1).astype(str) + ')')
    meta['analysis_name'] = meta['sample'].map(sample_names) + ' | ' + meta['spot_name']
    if meta['analysis_name'].str.lower().duplicated().any():
        raise ImportError_('Analysis names are not unique')
    meta['id'] = np.arange(len(meta)) + 1
    source_columns = [c for c in df.columns if not c.startswith('_')]
    meta['duplicate_row'] = df.duplicated(source_columns, keep=False).to_numpy()

    # Which rows carry U-Pb geochronology, and which cells therefore leave the geochemical values
    upb_row = df[list(UPB_COLUMNS)].notna().any(axis=1).to_numpy()
    no_rows = np.zeros(len(df), dtype=bool)
    geochem_present = {m['column']: df[m['column']].notna().to_numpy() &
                       ~(upb_row if m['column'] in UPB_COMPANION_COLUMNS else no_rows) for m in column_map}
    has_geochem = np.zeros(len(df), dtype=bool)
    for mask in geochem_present.values():
        has_geochem |= mask
    # Every row keeps a geochemical analysis unless all of its values went to UPbAnalyses
    make_geochem = has_geochem | ~upb_row
    geochem_id = np.where(make_geochem, np.cumsum(make_geochem), 0)

    upb_ctx = TreeBuilder('UPbAnalysisContexts')
    upb_ctx.add((SOURCE_LABEL,))
    upb_ctx.add((CONTEXT_DUPLICATE_ROW,))
    upb_ctx_ids, upb_ctx_rows = upb_ctx.build()
    insert_rows(conn, 'UPbAnalysisContexts', tree_rows(upb_ctx_rows, 'analysis context', 'UPbAnalysisContextID',
                                                       'ParentUPbAnalysisContextID', 'UPbAnalysisContextParentRow',
                                                       'UPbAnalysisContextName', 'UPbAnalysisContextDescription'))
    ma = age_units[UPB_AGE_UNIT.lower()]

    grain_rows, spot_rows, analysis_rows, upb_rows = [], [], [], []
    grain_links, spot_links, analysis_links, upb_links = [], [], [], []
    src_ctx = analysis_ctx_ids[(SOURCE_LABEL,)]
    dup_ctx = analysis_ctx_ids[(CONTEXT_DUPLICATE_ROW,)]
    for i, r in enumerate(meta.itertuples(index=False)):
        rid, sid = int(r.id), int(r.sample) + 1
        ref_id = ref_ids[int(r.georoc_ref)]
        row_desc = describe([('row', int(r.row))])
        mineral_id = mineral_ids.get(g(r, 'MINERAL'))
        grain_rows.append({'GrainID': rid, 'GrainName': r.analysis_name, 'GrainCompositionID': mineral_id,
                           'GrainDescription': describe([('grain size', g(r, 'GRAIN SIZE'))])})
        for c, root in GRAIN_CONTEXT_ROOTS.items():
            v = g(r, c)
            if not is_blank(v):
                grain_links.append({'GrainID': rid, 'GrainContextID': grain_ctx_ids[(root, v)]})
        spot_notes = []
        if r.spot_date is not None:
            spot_notes.append(('SPOT stored as an Excel date', r.spot_date[1].date().isoformat()))
        if is_blank(g(r, 'SPOT')):
            spot_notes.append(('SPOT', '(blank)'))
        elif r.spot_name != r.label:
            spot_notes.append(('SPOT', r.label))
        spot_rows.append({'SpotID': rid, 'SpotName': r.spot_name, 'AliquotID': sid, 'GrainID': rid,
                          'SpotCompositionID': mineral_id, 'SpotDescription': describe(spot_notes)})
        rc = g(r, 'RIM/CORE (MINERAL GRAINS)')
        if not is_blank(rc):
            spot_links.append({'SpotID': rid, 'SpotContextID': spot_ctx_ids[(rc,)]})

        if make_geochem[i]:
            gid = int(geochem_id[i])
            analysis_rows.append({'GeoChemAnalysisID': gid, 'GeoChemAnalysisName': r.analysis_name, 'SpotID': rid,
                                  'ReferenceID': ref_id, 'Rejected': 0, 'GeoChemAnalysisDescription': row_desc})
            analysis_links.append((gid, src_ctx))
            if r.duplicate_row:
                analysis_links.append((gid, dup_ctx))

        if upb_row[i]:
            uid = len(upb_rows) + 1
            rec = {'UPbAnalysisID': uid, 'UPbAnalysisName': r.analysis_name, 'SpotID': rid, 'ReferenceID': ref_id,
                   'Rejected': 0, 'UPbAnalysisDescription': row_desc}
            for column, target in {**UPB_COLUMNS, **UPB_COMPANION_COLUMNS}.items():
                vals = split_values(df[column].iat[i])
                if len(vals) > 1:
                    raise ImportError_(f'Row {int(r.row)}: {column} holds several values ({df[column].iat[i]!r}); '
                                       f'UPbAnalyses.{target} takes one')
                rec[target] = vals[0] if vals else None
            if any(rec[t] is not None for t in UPB_COLUMNS.values() if t.endswith('Age')):
                rec['AgeUnitID'] = ma
            upb_rows.append(rec)
            upb_links.append({'UPbAnalysisID': uid, 'UPbAnalysisContextID': upb_ctx_ids[(SOURCE_LABEL,)]})
            if r.duplicate_row:
                upb_links.append({'UPbAnalysisID': uid, 'UPbAnalysisContextID': upb_ctx_ids[(CONTEXT_DUPLICATE_ROW,)]})

    insert_rows(conn, 'Grains', grain_rows)
    insert_rows(conn, 'Grains_GrainContexts', grain_links)
    insert_rows(conn, 'Spots', spot_rows)
    insert_rows(conn, 'Spots_SpotContexts', spot_links)
    insert_rows(conn, 'GeoChemicalAnalyses', analysis_rows)
    # UPbAnalyses rows have different keys depending on which values exist; normalise to one column set
    upb_cols = ['UPbAnalysisID', 'UPbAnalysisName', 'SpotID', 'ReferenceID', 'Rejected', 'UPbAnalysisDescription',
                'AgeUnitID'] + list(UPB_COLUMNS.values()) + list(UPB_COMPANION_COLUMNS.values())
    insert_rows(conn, 'UPbAnalyses', [{c: rec.get(c) for c in upb_cols} for rec in upb_rows])
    insert_rows(conn, 'UPbAnalyses_UPbAnalysisContexts', upb_links)

    # ---------------- Values (wide -> long)
    print('Importing analytical values')
    value_rows, multi_ids, ref_links = [], set(), set()
    for m in column_map:
        series = df[m['column']]
        present = geochem_present[m['column']]
        for aid, cell in zip(geochem_id[present], series.to_numpy()[present]):
            aid = int(aid)
            values = split_values(cell)
            if len(values) > 1:
                multi_ids.add(aid)
            for v in values:
                value_rows.append((aid, m['analyte_id'], v, m['unit_id']))
            if m['context']:
                ref_links.add((aid, analysis_ctx_ids[m['context']]))
    value_rows.sort(key=lambda t: t[0])   # stable: keeps column order and multi-value order within an analysis
    conn.executemany('INSERT INTO GeoChemicalAnalysisValues (GeoChemAnalysisID, GeoChemAnalyteID, '
                     'GeoChemAnalyteValue, GeoChemAnalyteUnitID) VALUES (?, ?, ?, ?)', value_rows)
    print(f'  GeoChemicalAnalysisValues: {len(value_rows)} rows ({len(multi_ids)} analyses with multi-value cells)')
    analysis_links += [(aid, analysis_ctx_ids[(CONTEXT_MULTI_VALUE,)]) for aid in multi_ids]
    analysis_links += list(ref_links)
    insert_rows(conn, 'GeoChemicalAnalyses_GeoChemicalAnalysisContexts',
                [{'GeoChemAnalysisID': a, 'GeoChemAnalysisContextID': c} for a, c in sorted(set(analysis_links))])

    # ---------------- Sanity checks before commit
    expected = sum(len(split_values(x)) for m in column_map
                   for x in df[m['column']].to_numpy()[geochem_present[m['column']]])
    if expected != len(value_rows):
        raise ImportError_(f'Value count mismatch: expected {expected}, built {len(value_rows)}')
    if not np.all(make_geochem | upb_row):
        raise ImportError_('Some source rows have no analysis')
    fk = conn.execute('PRAGMA foreign_key_check').fetchall()
    if fk:
        raise ImportError_(f'Foreign key violations: {fk[:10]}')


if __name__ == '__main__':
    args = sys.argv[1:]
    data = args[0] if len(args) > 0 else DATA_FILE
    database = args[1] if len(args) > 1 else DB_FILE
    report = args[2] if len(args) > 2 else None
    sys.exit(0 if GEOROC_importer(data, database, report) else 1)