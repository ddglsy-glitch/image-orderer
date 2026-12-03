"""Plain-text business fields for human-readable spreadsheet exports."""
import csv


def formula_like(value):
    return isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@", "＝", "＋", "－", "＠"))


def write_rows(stream, fields, records, *, literal_text=True):
    writer = csv.writer(stream)
    writer.writerow(fields)
    for row in records:
        values = (row.get(field) for field in fields)
        writer.writerow("'" + value if literal_text and formula_like(value) else value for value in values)
