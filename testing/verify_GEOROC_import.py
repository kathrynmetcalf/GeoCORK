"""
Round-trip check for Import_GEOROC_Spinels_to_sql.py.

Rebuilds every GEOROC source row from the GeoCORK database and compares it cell by cell with the export.
Numbers must match exactly (as doubles); text must match after trimming leading/trailing spaces, which the
importer removes.

    python verify_GEOROC_import.py <export.xlsx> <imported.db>
"""
import re
import sys
import sqlite3
from collections import defaultdict

import numpy as np
import pandas as pd

import Import_GEOROC_Spinels_to_sql as imp


def parse_desc(text) -> dict:
    """'GEOROC a: x | GEOROC b: y' -> {'a': 'x', 'b': 'y'}"""
    if not text:
        return {}
    out = {}
    for part in re.split(r'\s\|\s(?=GEOROC )', text):
        m = re.match(r'^GEOROC (.+?): (.*)$', part, re.S)
        if m:
            out[m.group(1)] = m.group(2)
    return out


def unrange(value, err, note):
    """Inverse of imp.range_mid -> (min, max)."""
    if note:
        m = re.match(r'^(min|max) only (.+)$', note)
        if m:
            v = float(m.group(2))
            return (v, None) if m.group(1) == 'min' else (None, v)
        lo, hi = note.split(' to ')
        return float(lo), float(hi)
    if value is None:
        return None, None
    return value, value


def tree(conn, table, prefix, desc_key):
    """id -> (parent id, original leaf name)."""
    out = {}
    for i, p, n, d in conn.execute(f'SELECT {prefix}ID, Parent{prefix}ID, {prefix}Name, {prefix}Description FROM {table}'):
        path = parse_desc(d).get(desc_key)
        out[i] = (p, path.split(' / ')[-1] if path else n)
    return out


def path_of(t, node):
    names = []
    while node is not None:
        parent, name = t[node]
        names.append(name)
        node = parent
    return names[::-1]


def verify(data_file, db):
    df, _ = imp.load_data(data_file)
    conn = sqlite3.connect(db)
    raw = pd.read_excel(data_file, sheet_name=0, engine='openpyxl', dtype={'SAMPLE NAME': object})
    trimmed = int(sum(((raw[c].map(lambda x: isinstance(x, str) and x != x.strip())).sum()) for c in raw.columns))

    # ---- lookups
    refs = {i: parse_desc(d) for i, d in conn.execute('SELECT ReferenceID, ReferenceDescription FROM "References"')}
    gps = {i: (la, lo, el, ee) for i, la, lo, el, ee in
           conn.execute('SELECT GPSLocationID, GPSLatDeg, GPSLonDeg, GPSElev, GPSElevError FROM GPSLocations')}
    region_t = tree(conn, 'Regions', 'Region', 'location path')
    rock_t = tree(conn, 'RockTypes', 'RockType', 'rock name path')
    sctx_t = tree(conn, 'SampleContexts', 'SampleContext', 'sample context path')
    gctx_t = tree(conn, 'GrainContexts', 'GrainContext', 'grain context path')
    spctx_t = tree(conn, 'SpotContexts', 'SpotContext', 'spot context path')
    settings = {i: n for i, n in conn.execute('SELECT SettingID, SettingName FROM Settings')}
    age_units = {i: a for i, a in conn.execute('SELECT AgeUnitID, AgeUnitAbbreviation FROM AgeUnits')}
    ages = {i: (v, age_units[u]) for i, v, u in conn.execute('SELECT SampleAgeID, DirectAge, DirectAgeUnitID FROM SampleAges')}
    comps = {i: n for i, n in conn.execute('SELECT SpotCompositionID, SpotCompositionName FROM SpotCompositions')}

    def links(sql):
        d = defaultdict(list)
        for a, b in conn.execute(sql):
            d[a].append(b)
        return d
    s_regions = links('SELECT SampleID, RegionID FROM Samples_Regions')
    s_rocks = links('SELECT SampleID, RockTypeID FROM Samples_RockTypes')
    s_ctx = links('SELECT SampleID, SampleContextID FROM Samples_SampleContexts')
    s_set = links('SELECT SampleID, SettingID FROM Samples_Settings')
    s_ages = links('SELECT SampleID, SampleAgeID FROM Samples_SampleAges ORDER BY rowid')
    g_ctx = links('SELECT GrainID, GrainContextID FROM Grains_GrainContexts')
    sp_ctx = links('SELECT SpotID, SpotContextID FROM Spots_SpotContexts')
    a_ctx = links('SELECT GeoChemAnalysisID, GeoChemAnalysisContextID FROM GeoChemicalAnalyses_GeoChemicalAnalysisContexts')
    actx_names = {i: n for i, n in conn.execute('SELECT GeoChemAnalysisContextID, GeoChemAnalysisContextName FROM GeoChemicalAnalysisContexts')}
    samples = {r[0]: r for r in conn.execute('SELECT SampleID, SampleName, SampleGPSLocationID, HeightDepth, '
                                             'HeightDepthError, SampleDescription FROM Samples')}

    # ---- reverse column map: (analyte, unit, reference context or None) -> column
    column_map = imp.build_column_map([c for c in df.columns if c not in imp.KEY_COLUMNS + imp.SAMPLE_COLUMNS
                                       + imp.SPOT_COLUMNS and c not in imp.UPB_COLUMNS
                                       and not c.startswith('_')], conn)
    upb_targets = {**imp.UPB_COLUMNS, **imp.UPB_COMPANION_COLUMNS}
    age_unit_ma = conn.execute('SELECT AgeUnitID FROM AgeUnits WHERE AgeUnitAbbreviation = ?', (imp.UPB_AGE_UNIT,)).fetchone()[0]
    upb = {}
    upb_sql = ', '.join(f'"{t}"' for t in upb_targets.values())
    for row in conn.execute(f'SELECT SpotID, ReferenceID, UPbAnalysisDescription, AgeUnitID, {upb_sql} FROM UPbAnalyses'):
        if row[3] is not None and row[3] != age_unit_ma:
            raise SystemExit(f'UPb ages not in {imp.UPB_AGE_UNIT} for spot {row[0]}')
        upb[row[0]] = (row[1], row[2], dict(zip(upb_targets, row[4:])))
    analyte_abbr = {i: a for i, a in conn.execute('SELECT GeoChemAnalyteID, GeoChemAnalyteAbbreviation FROM GeoChemicalAnalytes')}
    reverse = {}
    for m in column_map:
        ctx = f'{analyte_abbr[m["analyte_id"]]} vs {m["reference"]}' if m['reference'] else None
        key = (m['analyte_id'], m['unit_id'], ctx)
        if key in reverse:
            raise SystemExit(f'Ambiguous reverse mapping for {m["column"]} and {reverse[key]}')
        reverse[key] = m['column']
    ref_ctx_by_analyte = defaultdict(set)
    for m in column_map:
        if m['reference']:
            ref_ctx_by_analyte[m['analyte_id']].add(f'{analyte_abbr[m["analyte_id"]]} vs {m["reference"]}')

    values = defaultdict(list)
    for aid, an, v, u in conn.execute('SELECT GeoChemAnalysisID, GeoChemAnalyteID, GeoChemAnalyteValue, '
                                      'GeoChemAnalyteUnitID FROM GeoChemicalAnalysisValues ORDER BY GeoChemAnalysisValueID'):
        values[aid].append((an, u, v))

    rows = conn.execute('SELECT a.GeoChemAnalysisID, a.GeoChemAnalysisDescription, a.ReferenceID, s.SpotID, s.SpotName, '
                        's.SpotDescription, s.SpotCompositionID, g.GrainID, g.GrainDescription, al.SampleID '
                        'FROM Spots s LEFT JOIN GeoChemicalAnalyses a ON a.SpotID = s.SpotID '
                        'JOIN Grains g ON s.GrainID = g.GrainID JOIN Aliquots al ON s.AliquotID = al.AliquotID').fetchall()
    if len(rows) != len(df):
        raise SystemExit(f'{len(rows)} spots in the database, {len(df)} rows in the export')

    rebuilt = {}
    for aid, adesc, ref_id, spot_id, spot_name, spot_desc, comp_id, grain_id, grain_desc, sid in rows:
        if aid is None:   # all of this row's values went to UPbAnalyses
            ref_id, adesc = upb[spot_id][0], upb[spot_id][1]
        src_row = int(parse_desc(adesc)['row'])
        s = samples[sid]
        sd = parse_desc(s[5])
        rec = {'CITATION': refs[ref_id]['citation'], 'SAMPLE NAME': sd.get('sample name', s[1]),
               'LOCATION COMMENT': sd.get('location comment')}
        st = [settings[x] for x in s_set[sid]]
        rec['TECTONIC SETTING'] = st[0] if st else None
        if s_regions[sid]:
            deepest = max(s_regions[sid], key=lambda r: len(path_of(region_t, r)))
            rec['LOCATION'] = sd.get('location', ' / '.join(path_of(region_t, deepest)))
        else:
            rec['LOCATION'] = None
        rock = [path_of(rock_t, r)[-1] for r in s_rocks[sid]]
        rec['ROCK NAME'] = rock[0] if rock else imp.ROCK_NAME_NONE
        for col, root in imp.SAMPLE_CONTEXT_ROOTS.items():
            vals = [path_of(sctx_t, c)[-1] for c in s_ctx[sid] if path_of(sctx_t, c)[0] == root]
            rec[col] = vals[0] if vals else None
        g = gps.get(s[2], (None, None, None, None))
        rec['LATITUDE (MIN.)'], rec['LATITUDE (MAX.)'] = unrange(g[0], None, sd.get('latitude'))
        rec['LONGITUDE (MIN.)'], rec['LONGITUDE (MAX.)'] = unrange(g[1], None, sd.get('longitude'))
        rec['ELEVATION (MIN.)'], rec['ELEVATION (MAX.)'] = unrange(g[2], g[3], sd.get('elevation'))
        rec['DRILLING DEPTH (MIN.)'], rec['DRILLING DEPTH (MAX.)'] = unrange(s[3], s[4], sd.get('drilling depth'))
        for col, unit in imp.SAMPLE_AGE_COLUMNS.items():
            rec[col] = imp.split_values(sd[col]) if col in sd else [ages[a][0] for a in s_ages[sid] if ages[a][1] == unit]
        rec['MINERAL'] = comps.get(comp_id)
        spd = parse_desc(spot_desc)
        rec['SPOT'] = None if spd.get('SPOT') == '(blank)' else spd.get('SPOT', spot_name)
        rec['_spot_date'] = spd.get('SPOT stored as an Excel date')
        for col, root in imp.GRAIN_CONTEXT_ROOTS.items():
            vals = [path_of(gctx_t, c)[-1] for c in g_ctx[grain_id] if path_of(gctx_t, c)[0] == root]
            rec[col] = vals[0] if vals else None
        rc = [path_of(spctx_t, c)[-1] for c in sp_ctx[spot_id]]
        rec['RIM/CORE (MINERAL GRAINS)'] = rc[0] if rc else None
        rec['GRAIN SIZE'] = parse_desc(grain_desc).get('grain size')
        ctx_names = {actx_names[c] for c in a_ctx[aid]}
        cells = defaultdict(list)
        for an, u, v in values[aid]:
            refs_here = ref_ctx_by_analyte.get(an, set()) & ctx_names
            key = (an, u, next(iter(refs_here)) if refs_here else None)
            if key not in reverse:
                key = (an, u, None)
            cells[reverse[key]].append(v)
        if spot_id in upb:
            if upb[spot_id][0] != ref_id:
                raise SystemExit(f'Spot {spot_id}: UPb and geochemical analyses cite different references')
            for column, v in upb[spot_id][2].items():
                if v is not None:
                    cells[column].append(v)
        rec['_values'] = cells
        rebuilt[src_row] = rec

    # ---- compare
    mismatches = defaultdict(list)
    analytical = [m['column'] for m in column_map] + list(imp.UPB_COLUMNS)
    text_cols = [c for c in imp.KEY_COLUMNS + imp.SAMPLE_COLUMNS + imp.SPOT_COLUMNS if c not in imp.SAMPLE_AGE_COLUMNS]
    n_cells = 0
    rows_by_src = [rebuilt.get(int(x)) for x in df['_row']]
    if any(x is None for x in rows_by_src):
        raise SystemExit('Some source rows have no analysis')

    def same(a, b):
        if imp.is_blank(a) and imp.is_blank(b):
            return True
        if imp.is_blank(a) or imp.is_blank(b):
            return False
        if isinstance(a, (int, float, np.integer, np.floating)) or isinstance(b, (int, float, np.integer, np.floating)):
            try:
                return float(a) == float(b)
            except (TypeError, ValueError):
                return str(a) == str(b)
        return str(a) == str(b)

    for col in text_cols:
        for i, (v, rec) in enumerate(zip(df[col], rows_by_src)):
            n_cells += 1
            got = rec[col]
            if col == 'SPOT':
                if rec['_spot_date']:
                    ok = df['_spot_date'].iat[i] is not None and df['_spot_date'].iat[i][1].date().isoformat() == rec['_spot_date']
                    if not ok:
                        mismatches[col].append((i + 2, v, got))
                    continue
                v = imp.spot_label(v, None)
            if not same(v, got):
                mismatches[col].append((i + 2, v, got))
    for col in imp.SAMPLE_AGE_COLUMNS:
        for i, (v, rec) in enumerate(zip(df[col], rows_by_src)):
            n_cells += 1
            if imp.split_values(v) != rec[col]:
                mismatches[col].append((i + 2, v, rec[col]))
    for col in analytical:
        for i, (v, rec) in enumerate(zip(df[col], rows_by_src)):
            n_cells += 1
            if imp.split_values(v) != rec['_values'].get(col, []):
                mismatches[col].append((i + 2, v, rec['_values'].get(col)))

    print(f'U-Pb analyses: {len(upb)}; geochemical analyses: {sum(1 for r in rows if r[0] is not None)}')
    print(f'Compared {n_cells:,} cells ({len(df):,} rows x {len(text_cols) + 2 + len(analytical)} columns)')
    print(f'Source text cells with leading/trailing spaces (trimmed by the importer): {trimmed}')
    print(f'SPOT cells stored as Excel dates (checked against the stored date): {int(df["_spot_date"].notna().sum())}')
    if mismatches:
        for col, items in mismatches.items():
            print(f'MISMATCH {col}: {len(items)} e.g. {items[:3]}')
        return False
    print('Round trip OK: every cell rebuilt exactly from the database')
    return True


if __name__ == '__main__':
    DATA_FILE = '/Users/jarrodburges/Downloads/GEOROC-GEOCORK/2024-12-SGFTFN_SPINELS_GEOROC_COMPILED_EXPORT.xlsx'
    DB_FILE = '/Users/jarrodburges/Downloads/GEOROC-GEOCORK/GEOROC_Spinels_2024-12.db'
    sys.exit(0 if verify(DATA_FILE, DB_FILE) else 1)
