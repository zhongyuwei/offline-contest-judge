"""Standard CSV and minimal OOXML workbook; no Excel installation needed."""
import csv
import io
import zipfile
from xml.sax.saxutils import escape


def ranked(run):
    rows = []
    for student in run['students']:
        results = run['results'].get(student, {})
        scores = [results.get(p['id'], {}).get('score') for p in run['problems']]
        complete = len(results) == len(run['problems'])
        total = round(sum(x for x in scores if x is not None), 2)
        rows.append(dict(student=student, scores=scores, total=total, complete=complete))
    rows.sort(key=lambda x: (-x['total'], x['student']))
    last, rank = None, 0
    for index, row in enumerate(rows, 1):
        if row['total'] != last:
            rank = index
        row['rank'] = rank
        last = row['total']
    return rows


def tables(run):
    summary = [['排名', '学生'] + [p['title'] + ' (' + p['id'] + ')' for p in run['problems']]
               + ['总分', '评测状态']]
    for row in ranked(run):
        summary.append([row['rank'], row['student']] + row['scores'] +
                       [row['total'], run['status'] if row['complete'] else '未完成'])
    details = [['学生', '题目', '题目状态', '题目得分', '测试点', '状态', '时间(ms)', '内存(MiB)', '说明',
                '计时方式', '实际耗时(ms)']]
    for student, results in run['results'].items():
        for ident, result in results.items():
            for case in result['cases'] or [dict(name='', status=result['status'], message=result['message'])]:
                details.append([student, ident, result['status'], result['score'], case['name'],
                                case['status'], case.get('time_ms', ''), case.get('memory_mb', ''),
                                case.get('message', ''),
                                ('CPU' if case.get('time_basis') == 'cpu' else '墙钟') if 'time_ms' in case else '',
                                case.get('wall_time_ms', case.get('time_ms', ''))])
    return summary, details


def csv_bytes(run):
    stream = io.StringIO(newline='')
    writer = csv.writer(stream)
    for row in tables(run)[0]:
        # Prevent spreadsheet formula execution in teacher-controlled labels/names.
        writer.writerow(["'" + v if isinstance(v, str) and v.lstrip().startswith(('=', '+', '-', '@')) else v
                         for v in row])
    return stream.getvalue().encode('utf-8-sig')


def xlsx_bytes(run):
    def xml_text(value):
        return escape(''.join(c for c in str(value)[:32767] if c in '\t\n\r' or
                              32 <= ord(c) <= 0xD7FF or 0xE000 <= ord(c) <= 0xFFFD))

    def column(n):
        out = ''
        while n:
            n, digit = divmod(n - 1, 26)
            out = chr(65 + digit) + out
        return out

    stream = io.BytesIO()
    with zipfile.ZipFile(stream, 'w', zipfile.ZIP_DEFLATED) as archive:
        archive.writestr('[Content_Types].xml', '''<?xml version="1.0" encoding="UTF-8"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
<Default Extension="xml" ContentType="application/xml"/>
<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>
<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>
<Override PartName="/xl/worksheets/sheet2.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>
</Types>''')
        archive.writestr('_rels/.rels', '''<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/></Relationships>''')
        archive.writestr('xl/workbook.xml', '''<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="成绩汇总" sheetId="1" r:id="rId1"/><sheet name="测试点明细" sheetId="2" r:id="rId2"/></sheets></workbook>''')
        archive.writestr('xl/_rels/workbook.xml.rels', '''<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/><Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet2.xml"/></Relationships>''')
        for sheet_index, rows in enumerate(tables(run), 1):
            body = []
            for row_index, row in enumerate(rows, 1):
                cells = []
                for col, value in enumerate(row, 1):
                    ref = column(col) + str(row_index)
                    if isinstance(value, (int, float)):
                        cells.append('<c r="%s"><v>%s</v></c>' % (ref, value))
                    else:
                        cells.append('<c r="%s" t="inlineStr"><is><t xml:space="preserve">%s</t></is></c>'
                                     % (ref, xml_text('' if value is None else value)))
                body.append('<row r="%s">%s</row>' % (row_index, ''.join(cells)))
            archive.writestr('xl/worksheets/sheet%d.xml' % sheet_index,
                            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                            '<sheetViews><sheetView workbookViewId="0"><pane ySplit="1" topLeftCell="A2" state="frozen"/></sheetView></sheetViews>'
                            '<cols><col min="1" max="30" width="20" customWidth="1"/></cols><sheetData>'
                            + ''.join(body) + '</sheetData></worksheet>')
    return stream.getvalue()
