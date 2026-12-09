from collections import Counter
from decimal import Decimal

from openpyxl import Workbook
from openpyxl.styles import Font
from openpyxl.utils import get_column_letter


def build_report(tasks, areas, funding_list):
    teams = dict.fromkeys([areas] if isinstance(areas, str) else areas)
    totals = {}
    labels = {}
    details = []
    for task in tasks:
        team = task.get('area') or 'Команда не указана'
        teams[team] = None
        seconds = task.get('estimate_seconds')
        hours = (Decimal(str(seconds)) / 3600 if seconds is not None
                 else Decimal(str(task.get('estimation') or 0)))
        projects = {}
        for project in funding_list(task):
            code, name = project.get('code'), project.get('name')
            key = project.get('uuid') or code or name
            if key:
                projects[key] = ' · '.join(dict.fromkeys(
                    part for part in (code, name) if part and part not in ('⏳', '…'))) or str(key)
        for key, label in projects.items():
            labels[key] = label
            totals.setdefault(key, Counter())[team] += hours / 8
        details.append([task.get('number'), task.get('name'), team,
                        ', '.join(projects.values()), hours * 60, hours, hours / 8])
    rows = []
    for key in sorted(totals, key=lambda k: labels[k]):
        values = [totals[key][team] for team in teams]
        rows.append([labels[key], *values, sum(values)])
    footer = ['Всего', *[sum(row[i] for row in rows) for i in range(1, len(teams) + 2)]]
    return dict(headers=['Проект', *teams, 'Всего, ЧД'], rows=rows, footer=footer, details=details)


def write_workbook(report, output):
    book = Workbook()
    summary = book.active
    summary.title = 'Сводка, ЧД'
    detail = book.create_sheet('Задачи')
    for sheet, headers, rows in (
        (summary, report['headers'], [*report['rows'], report['footer']]),
        (detail, ['Номер', 'Название', 'Команда', 'Проекты', 'Минуты', 'Часы', 'ЧД'], report['details']),
    ):
        for index, row in enumerate([headers, *rows], 1):
            sheet.append(row)
            for cell in sheet[index]:
                if isinstance(cell.value, str):
                    cell.data_type = 's'
                if index == 1 or (sheet == summary and index == len(rows) + 1):
                    cell.font = Font(bold=True)
        for i, column in enumerate(sheet.columns, 1):
            width = max(len(str(cell.value or '')) for cell in column)
            sheet.column_dimensions[get_column_letter(i)].width = min(70, max(14, width + 2))
        sheet.freeze_panes = 'B2'
    detail.auto_filter.ref = detail.dimensions
    book.save(output)
