"""Command line for the event-based workflow."""
import argparse
import json
import math
import os
from pathlib import Path
import subprocess

from . import adopt, brief, context, events, machine, overview, profile, rounds, scoring, versions


def require_full_period(command):
    if os.environ.get('RFLOW_SELECTION_ONLY') == '1':
        raise ValueError(f'选择期禁用 {command}，请查阅选择期封存摘要')


def status(trader):
    require_full_period('status')
    _, directory = adopt.trader_paths(trader)
    journal = events.read(directory / 'events.jsonl')
    if not journal:
        raise ValueError('not adopted; run adopt first')
    state = machine.replay(journal)
    cfg = profile.load(directory)
    print(f"交易员：{trader}；状态：{state['lifecycle']}；当前版本：{state['current_version']}")
    print(f'匹配度标准：{scoring.MATCHING_STANDARD}')
    print('当前轮次：' + (state['active_round'] or '无') + '；待合并：' + ('是' if machine.pending_merge(state) else '否'))
    print('冻结线：' + '；'.join(f"{k}={v['version']}" for k, v in state['components'].items()))
    numbered = [v for v in state['versions'] if v['version'].startswith('v') and v['version'][1:].isdigit()]
    for version in numbered:
        score, holdout = versions.scores(version, cfg, directory)
        selected = versions.selection_score(version, cfg, directory)
        print(f"{version['version']} 匹配度：转正口径 {versions.format_score(selected['score'])}；"
              f"完整年度口径（v3 历史） {versions.format_score(score['score'])}；最低年：{selected['worst_year'] or '—'}")
        selection = versions.selection_account(version, cfg, directory)['annual']
        for year, row in selected['annual'].items():
            evidence = selection.get(year, {})
            print('  转正 ' + versions.format_year(year, row) +
                  f"；待定 {evidence.get('peak_pending', '—')} 段")
        for year, row in {**score['annual'], **holdout['annual']}.items():
            label = year + (' 留出*' if year == str(cfg['holdout']['year']) else '')
            print('  完整年度（v3 历史） ' + versions.format_year(label, row))
    current = next((v for v in state['versions'] if v['version'] == state['current_version']), None)
    if current:
        score = versions.selection_score(current, cfg, directory)
        print('复刻成功分数标准：' + ('达到' if scoring.succeeded(score, cfg) else '未达到'))
    if state['history']:
        last = state['history'][-1]
        mechanism = str(last.get('mechanism') or '')
        summary = mechanism[:75] + ('…' if len(mechanism) > 75 else '')
        print(f"上一轮：{last.get('id')} {last.get('verdict')}；{summary}")
    labels = {'passed': '通过', 'failed': '未通过', 'unchecked': '未检查', 'pending': '待核对'}
    g1 = state.get('g1', {})
    gaps = []
    if current:
        rows = current['scorecard'][cfg['capital']['acceptance_profile']]
        for year in map(str, cfg['selection_years']):
            card, actual = cfg['behaviour_card'][year], rows[year]['return']
            target = card.get('return')
            if card.get('sources', {}).get('return') and target is not None and target > -1 and actual > -1:
                gaps.append((abs(math.log1p(actual)-math.log1p(target)), year))
    gap, year = max(gaps) if gaps else (None, None)
    difference = f'{year} 年账户对数差 {gap:.2f}' if gaps else '账户差距资料不足'
    print(f'当前差距：{difference}；G1：' + '；'.join(
        f"{v} {labels.get(row.get('status') if isinstance(row, dict) else row, '未知')}" for v, row in g1.items()))
    decisions = {'fidelity thresholds': '保真阈值', 'return gap threshold': '账户差距阈值',
                 'long/short behaviour': '多空比例', 'forward shadow recording': '前向影子记录'}
    pending = machine.pending_decisions(state)
    print('待用户决定：' + ('；'.join(decisions.get(row['item'], row['item']) +
          ('（阻断）' if row['blocking'] else '（不阻断）') for row in pending) if pending else '无'))
    if g1 and all(isinstance(row, dict) and row.get('status') == 'passed' for row in g1.values()):
        print('下一步：运行 next 查看当前步骤。')
    else:
        print('下一步：查看 G1 凭据；在当前版本通过 G1 前不开策略轮。')
    print(overview.summary(directory, state))
    return state


def main():
    parser = argparse.ArgumentParser(description='交易员复刻流程')
    parser.add_argument('command', choices=('status', 'next', 'overview', 'adopt', 'brief', 'ledger', 'profile',
                                           'open', 'plan', 'review', 'prereg', 'run', 'verify',
                                           'record', 'repair-cache', 'checkpoint', 'abort', 'resume', 'approve', 'decision',
                                           'clean', 'auto'))
    parser.add_argument('trader', nargs='?', default='martin_luk')
    parser.add_argument('--line', choices=('regime', 'selection', 'trading', 'conversion', 'merge', 'joint'))
    parser.add_argument('--mechanism', default=None)
    parser.add_argument('--scope', default='common')
    parser.add_argument('--kind', choices=('strategy', 'patch', 'bootstrap'), default='strategy')
    parser.add_argument('--file')
    parser.add_argument('--why')
    parser.add_argument('--resume-why')
    parser.add_argument('--apply', action='store_true')
    review_group = parser.add_mutually_exclusive_group()
    review_group.add_argument('--pass', dest='passed', action='store_true')
    review_group.add_argument('--reject')
    parser.add_argument('--reason')
    parser.add_argument('--round', dest='round_id')
    parser.add_argument('--by')
    parser.add_argument('--value')
    parser.add_argument('--authority', help='负责人决定的用户授权依据')
    parser.add_argument('--trader', dest='decision_trader', default='martin_luk')
    parser.add_argument('--directory', help='隔离副本的 flow 目录')
    args = parser.parse_args()
    try:
        if args.command in ('overview', 'next'):
            require_full_period(args.command)
        if args.command in ('approve', 'decision'):
            item = args.trader
            if item == 'martin_luk' or not args.by:
                raise ValueError('specify an item and --by user or authorized owner')
            _, directory = adopt.trader_paths(args.decision_trader)
            payload = {'item': item, 'by': args.by}
            if args.command == 'decision':
                payload['value'] = args.value
                if args.authority:
                    payload['authority'] = args.authority
            elif item == 'fidelity thresholds':
                raise ValueError('fidelity acceptance has been retired')
            events.append(directory, [{'type': 'approved' if args.command == 'approve' else 'decision_recorded',
                                       'data': payload}])
            overview.refresh(directory)
            print('决定已记录。')
        elif args.command == 'adopt':
            state = adopt.adopt(args.trader)
            print(f"已迁移 {args.trader}：{len(state['history'])} 条历史，总版本 {state['current_version']}")
        elif args.command == 'status':
            status(args.trader)
        elif args.command == 'brief':
            print(brief.render(args.trader, args.line or 'merge', args.mechanism), end='')
        elif args.command == 'ledger':
            _, directory, state = brief.state_for(args.trader)
            evidence = directory/'history_scores.json'
            scores = profile.read(evidence)['rounds'] if evidence.exists() else {}
            print(brief.ledger(state, args.line, args.mechanism, scores=scores))
        elif args.command == 'profile':
            _, directory = adopt.trader_paths(args.trader)
            try:
                settings = profile.load(directory)
                context.validate_profile(directory, settings, rounds.state(directory))
                if not settings['stage'].get('identity'):
                    raise ValueError('context profile has no data and code identity')
            except ValueError:
                if rounds.state(directory)['active_round']:
                    raise ValueError('cannot regenerate a context profile during a round')
                adapter = profile.adapter(directory)
                if not hasattr(adapter, 'build_context_profile'):
                    raise ValueError('this trader has no context profile generator')
                adapter.build_context_profile(directory)
                context.validate_profile(directory, profile.load(directory), rounds.state(directory))
            print(brief.profile_view(args.trader, args.line or 'merge'), end='')
        elif args.command == 'next':
            _, directory, state = brief.state_for(args.trader)
            if state['active_round']:
                current = state['rounds'][state['active_round']]
                commands = {'OPENED': 'plan --file <plan.json>', 'PLANNED': 'review --pass 或 review --reject <原因>',
                            'REVIEWED': 'prereg', 'PREREGISTERED': 'run', 'RUNNING': '等待计算或 abort --reason <原因>',
                            'RAN': 'verify', 'VERIFIED': 'record'}
                print(f"{current['id']}：{current['step']}。下一步：{commands[current['step']]}")
            else:
                print(f"{args.trader}：{state['current_version']}，无进行中轮次。")
                ready, reason, _ = overview.inspect(directory, state)
                if not ready:
                    print(f'先刷新全景页和当前版本分层诊断：{reason}；运行 overview。')
                else:
                    print('全景页及当前版本分层诊断已刷新；计划须引用 G 问题和 A/B/C 指标。')
                if state['lifecycle'] == 'CHECKPOINT':
                    print('当前处于检查点；查看 checkpoint，解决阻断事项后可 resume。')
                else:
                    print('运行 brief 和 profile 后，用 open --line <线> 开轮。')
                for path in brief.design_sources():
                    print(f'{path.relative_to(adopt.ROOT)}：{path.stat().st_size} 字节')
        else:
            _, default_directory = adopt.trader_paths(args.trader)
            directory = Path(args.directory).resolve() if args.directory else default_directory
            if args.command == 'overview':
                print('全景页：' + str(overview.refresh(directory)))
                print(overview.summary(directory))
            elif args.command == 'clean':
                from . import clean
                clean.run(directory, args.apply)
            elif args.command == 'auto':
                from . import auto
                if not args.file or not args.why:
                    raise ValueError('auto requires --file and --why')
                auto.run(directory, args.file, args.why, args.resume_why)
            elif args.command == 'open':
                if not args.line:
                    raise ValueError('open requires --line')
                scope = json.loads(args.scope) if args.scope.startswith('{') else args.scope
                print('已开轮：' + rounds.open_round(directory, args.line, scope, args.kind))
            elif args.command == 'plan':
                if not args.file:
                    raise ValueError('plan requires --file')
                why = args.why or str(Path(args.file).with_name('WHY_CN.md'))
                print(json.dumps(rounds.plan(directory, args.file, why), ensure_ascii=False))
            elif args.command == 'review':
                if not args.passed and not args.reject:
                    raise ValueError('review requires --pass or --reject')
                rounds.review(directory, args.passed, args.reject)
                print('审查已记录。')
            elif args.command == 'prereg':
                rounds.prereg(directory)
                print('任务书已预登记。')
            elif args.command == 'run':
                from . import runner
                print(json.dumps(runner.run(directory), ensure_ascii=False))
            elif args.command == 'verify':
                rounds.verify(directory)
                print('核对已记录。')
            elif args.command == 'record':
                print('判定：' + rounds.record(directory))
            elif args.command == 'repair-cache':
                if not args.round_id:
                    raise ValueError('repair-cache requires --round')
                rounds.repair_cache(directory, args.round_id)
                print('冻结缓存已核对。')
            elif args.command == 'checkpoint':
                print(json.dumps(rounds.checkpoint(directory, manual=True), ensure_ascii=False))
            elif args.command == 'abort':
                rounds.abort(directory, args.reason)
                print('轮次已中止。')
            elif args.command == 'resume':
                reason = Path(args.resume_why).read_text(encoding='utf-8') if args.resume_why else None
                rounds.resume(directory, reason)
                print('已恢复。')
    except (ValueError, OSError, KeyError, subprocess.CalledProcessError) as exc:
        parser.exit(1, f'错误：{exc}\n')


if __name__ == '__main__':
    main()
