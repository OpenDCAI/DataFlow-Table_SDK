"""Render inspectable offline acceptance evidence; never manufacture test status."""

import argparse
import hashlib
import html
import json
from pathlib import Path
import xml.etree.ElementTree as ET

import openpyxl


def esc(value):
    return html.escape(str(value))


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def code(value):
    return '<pre>' + esc(json.dumps(value, ensure_ascii=False, indent=2)) + '</pre>'


STYLE = """
*{box-sizing:border-box}body{margin:0;background:#f3f1e9;color:#183c3c;font:17px/1.6 'Microsoft YaHei',sans-serif}
main{max-width:1450px;margin:auto;padding:35px 45px}header{border-top:7px solid #14534d;padding-top:18px;display:flex;justify-content:space-between;gap:25px}
.eyebrow{font:15px Consolas,monospace;letter-spacing:2px;color:#637a73}h1{font-size:33px;margin:8px 0}h2{font-size:23px;margin:0 0 12px}p{margin:7px 0}.muted{color:#5e6c68;font-size:15px}.tag{border:1px solid #80958a;padding:8px 13px;align-self:flex-start;white-space:nowrap}
.stats{display:grid;grid-template-columns:repeat(4,1fr);gap:17px;margin:24px 0}.stat,.panel{background:#fffef9;border:1px solid #d4dbcf;border-radius:8px;padding:20px}.big{font:37px Georgia,serif;color:#154f47}.stat small{display:block;color:#61736d;font-size:14px}.grid{display:grid;grid-template-columns:1fr 1fr;gap:20px;margin:22px 0}.pass{color:#176249;font-weight:bold}.fail{color:#a23924;font-weight:bold}table{border-collapse:collapse;width:100%}td,th{text-align:left;padding:13px 15px;border-bottom:1px solid #dce1d6;vertical-align:top}th{background:#e7eee4;font-size:16px}td{font-size:16px}.num{color:#8b7348;font-family:Georgia,serif;font-size:24px}.note{border-left:4px solid #a88342;background:#eee8d8;padding:14px 18px;margin-top:18px;font-size:15px}pre{background:#eaf0eb;border-radius:5px;padding:15px;font:15px/1.5 Consolas,'Microsoft YaHei',monospace;white-space:pre-wrap;overflow-wrap:anywhere;margin:10px 0}.file{font:14px Consolas,monospace;overflow-wrap:anywhere}.sheet td,.sheet th{border:1px solid #aabbaf;text-align:center;font-size:20px;height:50px}.sheet th{background:#d8e7d4}footer{border-top:1px solid #c4cec1;padding-top:12px;margin-top:20px;color:#5b7068;font-size:14px}.caption{font-size:15px;color:#61716b}.pill{display:inline-block;background:#d9eadd;color:#215b44;padding:4px 11px;border-radius:4px;font-size:15px}
"""


def page(title, number, body, stamp, xml_hash):
    return ('<!doctype html><html lang="zh-CN"><meta charset="utf-8"><title>' + esc(title)
        + '</title><style>' + STYLE + '</style><main><header><div><div class="eyebrow">TABLEFLOW / EXTRACTION ACCEPTANCE</div><h1>'
        + esc(title) + '</h1><p class="muted">真实离线执行回执 · ' + esc(stamp)
        + '</p></div><div class="tag">验收截图 ' + number + ' / 03</div></header>' + body
        + '<footer>来源：本次 pytest JUnit 与临时文件回读。XML SHA256：<span class="file">'
        + xml_hash[:24] + '…</span><br>这是本地验收报告页，不是业务 Web UI 或在线模型评测截图。</footer></main></html>')


def build(root):
    source = root / 'junit.xml'
    suite = ET.parse(source).getroot().find('testsuite')
    cases = []
    for element in suite.findall('testcase'):
        evidence = next((json.loads(prop.get('value')) for prop in element.findall('./properties/property')
                         if prop.get('name') == 'evidence'), None)
        cases.append({'name': element.get('name'), 'class': element.get('classname'),
            'status': 'error' if element.find('error') is not None else
                      'failed' if element.find('failure') is not None else
                      'skipped' if element.find('skipped') is not None else 'passed',
            'evidence': evidence})

    def select(prefix):
        selected = [case for case in cases if case['name'].startswith(prefix)]
        if not selected:
            raise ValueError('Missing acceptance case: ' + prefix)
        return selected

    def evidence(prefix):
        selected = select(prefix)
        if len(selected) != 1 or not selected[0]['evidence']:
            raise ValueError('One recorded case required: ' + prefix)
        return selected[0]['evidence']

    groups = [
        ('显式业务说明与输出契约', '真实 Entry → SQL → 契约检查；enforce / observe 均覆盖',
         ['test_stage_forwards_explicit_context_contract', 'test_optional_fields_are_discoverable']),
        ('模型设置与旧接口兼容', '显式 fast 模型生效；省略选项不改变旧调用形状',
         ['test_stage_forwards_explicit_context_contract', 'test_stage_omitted_options']),
        ('图片及修复上下文', '图片不走 SQL；两种修复接口均保留原问题与业务说明',
         ['test_image_agent_receives', 'test_rejected_fast_attempt']),
        ('取数成功 ≠ 文件发布成功', '缺少表格 / 写入失败返回 stage failure，保留取数状态',
         ['test_missing_or_unwritable_artifact', 'test_stage_export_failure']),
        ('真实 XLSX / CSV 及下游路径', '回读合并单元格；无 CSV 时将主 XLSX 传给下游',
         ['test_image_only_payload', 'test_processing_can_consume']),
        ('残缺文件与旧路径隔离', '注入半写 CSV 失败，未暴露残片；旧路径被清除',
         ['test_image_only_payload_publishes_real_xlsx_and_uses_only_completed_csv[True]',
          'test_missing_or_unwritable_artifact', 'test_optional_fields_are_discoverable']),
        ('MCP / Router 摘要', '真实包装器返回失败状态、主路径及契约报告',
         ['test_mcp_tool_preserves', 'test_stage_forwards_explicit_context_contract']),
    ]
    rows = []
    group_receipts = []
    for index, (title, description, prefixes) in enumerate(groups, 1):
        selected = {case['name']: case for prefix in prefixes for case in select(prefix)}
        passed = all(case['status'] == 'passed' for case in selected.values())
        status = 'PASS' if passed else 'NOT PASS'
        group_receipts.append({'item': title, 'status': status, 'tests': list(selected)})
        rows.append(f'<tr><td class="num">{index:02}</td><td><b>{title}</b><br><span class="caption">{description}</span></td>'
                    f'<td>{len(selected)} 个场景</td><td class="{"pass" if passed else "fail"}">{status}</td></tr>')
    passed = sum(case['status'] == 'passed' for case in cases)
    direct = sum(case['class'].endswith(('test_extraction_stage_handoff', 'test_paper_section_audit')) for case in cases)
    overview = ('<div class="stats">'
        f'<div class="stat"><div class="big">{passed} / {len(cases)}</div><small>本次相关回归通过</small></div>'
        f'<div class="stat"><div class="big">{direct}</div><small>接口与交接专项场景</small></div>'
        '<div class="stat"><div class="big">7</div><small>逐项验收功能组</small></div>'
        '<div class="stat"><div class="big">0</div><small>本次付费模型调用</small></div></div>'
        '<table><tr><th>编号</th><th>功能与检查内容</th><th>证据覆盖</th><th>结果</th></tr>' + ''.join(rows) + '</table>'
        '<div class="note"><b>验证边界：</b>模型响应、视觉 agent 与故障为受控模拟；SQL 执行、契约检查、CSV/XLSX 写入及回读为真实操作。'
        '不证明真实模型正确率、OCR 质量、生产 20-call 预算或全局 V1–V3 已实现。</div>')

    enforce = evidence('test_stage_forwards_explicit_context_contract_and_model_with_real_sdk[enforce]')
    observe = evidence('test_stage_forwards_explicit_context_contract_and_model_with_real_sdk[observe]')
    faults = [evidence('test_missing_or_unwritable_artifact_is_stage_failure_and_clears_stale_paths[' + x + ']')
              for x in ('False', 'True')]
    contracts = '<div class="grid">'
    for data in (enforce, observe):
        summary = data['summary']
        contracts += '<section class="panel"><h2>' + esc(data['mode']) + '：同一重复键结果</h2>'
        contracts += '<p>业务说明进入生成上下文：<span class="pass">' + esc(data['context_reached_generation']) + '</span></p>'
        contracts += '<p>模拟生成调用：' + str(data['generation_calls_mocked']) + ' 次；未自动重试</p>'
        contracts += '<table><tr><th>id</th><th>name</th></tr>' + ''.join(
            '<tr><td>' + esc(row['id']) + '</td><td>' + esc(row['name']) + '</td></tr>' for row in data['rows_preserved']) + '</table>'
        contracts += code({'unique_check': data['contract']['status'],
            'duplicate_rows': data['contract']['violations'][0]['violating_rows'],
            'stage_success': summary['success'], 'publication': summary['publication']['status']}) + '</section>'
    contracts += '</div><section class="panel"><h2>故障注入 / 缺少结果：均明确拒绝交付</h2><table><tr><th>场景</th><th>取数状态</th><th>阶段状态</th><th>发布状态 / 旧路径</th></tr>'
    for fault in faults:
        summary = fault['summary']
        contracts += '<tr><td>' + ('缺少表格数据' if fault['missing_payload'] else '模拟磁盘写入失败')
        contracts += '</td><td>' + esc(summary['extraction_success']) + '</td><td>' + esc(summary['success'])
        contracts += '</td><td>' + esc(summary['publication']) + '<br>旧路径清除：' + esc(fault['stale_csv_removed'] and fault['stale_artifact_removed']) + '</td></tr>'
    contracts += '</table></section><div class="note">同一组 2 行数据被保留，没有为了通过唯一性检查而去重。'
    contracts += 'observe 允许发布但保留违例报告；enforce 拒绝发布。发布只表示文件生成，不等于业务语义 VERIFIED。</div>'

    good = evidence('test_image_only_payload_publishes_real_xlsx_and_uses_only_completed_csv[False]')
    fallback = evidence('test_image_only_payload_publishes_real_xlsx_and_uses_only_completed_csv[True]')
    file_receipts = []
    fixture_root = (root / 'fixtures').resolve()
    for data in (good, fallback):
        path = Path(data['summary']['extracted_artifact']).resolve()
        if not path.is_relative_to(fixture_root):
            raise ValueError('Artifact must belong to these synthetic fixtures')
        book = openpyxl.load_workbook(path)
        actual = {'merged_cells': [str(region) for region in book.active.merged_cells.ranges],
                  'rows': [list(row) for row in book.active.values]}
        book.close()
        if actual != data['workbook_read_back']:
            raise ValueError('Workbook no longer matches test receipt')
        file_receipts.append({'path': str(path), 'size': path.stat().st_size,
                              'sha256': digest(path), 'read_back': actual})
    workbook = '<div class="grid"><section class="panel"><h2>真实导出文件回读</h2><p class="caption">视觉识别输出为 stub；下面是生成的 XLSX 的实际单元格。</p><table class="sheet">'
    for row_index, row in enumerate(file_receipts[0]['read_back']['rows']):
        if row_index == 0 and 'A1:B1' in file_receipts[0]['read_back']['merged_cells']:
            workbook += '<tr><th colspan="2">' + esc(row[0]) + '</th></tr>'
        else:
            workbook += '<tr>' + ''.join('<td>' + esc(value) + '</td>' for value in row) + '</tr>'
    workbook += '</table><p>实际合并范围：<b>' + esc(file_receipts[0]['read_back']['merged_cells']) + '</b></p>'
    workbook += '<p>文件大小：' + str(file_receipts[0]['size']) + ' bytes</p><p class="file">SHA256: ' + file_receipts[0]['sha256'] + '</p></section>'
    workbook += '<section class="panel"><h2>配套 CSV 半写失败</h2>' + code({
        'failure_injected': fallback['csv_failure_injected'], 'primary_xlsx_exists': fallback['xlsx_exists'],
        'final_csv_exists': fallback['csv_exists'], 'publication': fallback['summary']['publication']['status'],
        'csv_path_advertised': fallback['summary']['extracted_csv']}) + '<p>CSV 不可用时保留完整 XLSX；Processing 的路径接入已验证，未调用其模型。</p></section></div>'
    mcp = evidence('test_mcp_tool_preserves_explicit_inputs_and_reports_publication_failure')
    summary = mcp['mcp_summary']
    workbook += '<section class="panel"><h2>MCP 工具实际返回的摘要</h2>' + code({
        key: summary[key] for key in ('stage', 'success', 'extraction_success', 'publication', 'extracted_artifact', 'error_type')})
    workbook += '<p class="caption">实际执行 build_stage_server 中的工具处理函数；SDK 注册器和模块结果为 stub，磁盘故障为注入。</p></section>'
    stamp, xml_hash = suite.get('timestamp'), digest(source)
    for name, title, number, body in (
            ('01-overview.html', '逐项验证总览', '01', overview),
            ('02-contracts.html', '契约与失败处理实证', '02', contracts),
            ('03-artifacts.html', '真实文件与工具反馈实证', '03', workbook)):
        (root / name).write_text(page(title, number, body, stamp, xml_hash), encoding='utf-8')
    report = {'junit_sha256': xml_hash, 'timestamp': stamp, 'passed': passed, 'tests': len(cases),
        'groups': group_receipts, 'cases': cases, 'artifacts': file_receipts,
        'initial_attempt': 'Sibling extraction_acceptance_20261029_1342/junit.xml retained: 68 setup errors from missing basetemp parent, not functional failures.',
        'scope': 'Offline acceptance. Mocked model/vision and injected faults; real SQL, contracts and file I/O. No paid inference.'}
    (root / 'evidence.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps({'tests': len(cases), 'passed': passed, 'recorded_cases': sum(c['evidence'] is not None for c in cases),
                      'verified_workbooks': len(file_receipts), 'html_pages': 3}))


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('root', type=Path)
    build(parser.parse_args().root.resolve())
