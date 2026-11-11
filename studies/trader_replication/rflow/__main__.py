"""Command line for the event-based workflow."""
import argparse
import json

from . import adopt, brief, events, machine


def status(trader):
    _, directory = adopt.trader_paths(trader)
    journal = events.read(directory / 'events.jsonl')
    if not journal:
        raise ValueError('not adopted; run adopt first')
    state = machine.replay(journal)
    print(f"交易员：{trader}；状态：{state['lifecycle']}；当前版本：{state['current_version']}")
    print('当前轮次：' + (state['active_round'] or '无') + '；待合并：' + ('是' if machine.pending_merge(state) else '否'))
    print('冻结线：' + '；'.join(f"{k}={v['version']}" for k, v in state['components'].items()))
    for version in [v for v in state['versions'] if v['version'] in ('v1', state['current_version'])]:
        years = version['scorecard']['L2.8']
        print(version['version'] + ' L2.8：' + '；'.join(
            f"{y} 峰前 {row['peak_held']}/{row['segments']}，收益 {row['return']:+.1%}"
            for y, row in years.items()))
    if state['history']:
        last = state['history'][-1]
        mechanism = str(last.get('mechanism') or '')
        summary = mechanism[:75] + ('…' if len(mechanism) > 75 else '')
        print(f"上一轮：{last.get('id')} {last.get('verdict')}；{summary}")
    labels = {'passed': '通过', 'failed': '未通过', 'unchecked': '未检查', 'pending': '待核对'}
    g1 = state.get('g1', {})
    print('当前差距：2025 年账户收益远低于公开资料；G1：' + '；'.join(
        f"{v} {labels.get(row.get('status') if isinstance(row, dict) else row, '未知')}" for v, row in g1.items()))
    decisions = {'fidelity thresholds': '保真阈值', 'return gap threshold': '账户差距阈值',
                 'long/short behaviour': '多空比例', 'forward shadow recording': '前向影子记录'}
    print('待用户决定：' + '；'.join(decisions.get(x, x) for x in state.get('required_decisions', [])))
    if g1 and all(isinstance(row, dict) and row.get('status') == 'passed' for row in g1.values()):
        print('下一步：运行 next 或 brief；轮次命令尚待 R3 实现。')
    else:
        print('下一步：查看 G1 凭据；在当前版本通过 G1 前不开策略轮。')
    return state


def main():
    parser = argparse.ArgumentParser(description='交易员复刻流程')
    parser.add_argument('command', choices=('status', 'next', 'adopt', 'brief', 'ledger', 'profile'))
    parser.add_argument('trader', nargs='?', default='martin_luk')
    parser.add_argument('--line', choices=('regime', 'selection', 'trading', 'conversion', 'merge', 'joint'))
    parser.add_argument('--mechanism', default=None)
    args = parser.parse_args()
    try:
        if args.command == 'adopt':
            state = adopt.adopt(args.trader)
            print(f"已迁移 {args.trader}：{len(state['history'])} 条历史，总版本 {state['current_version']}")
        elif args.command == 'status':
            status(args.trader)
        elif args.command == 'brief':
            print(brief.render(args.trader, args.line or 'merge', args.mechanism), end='')
        elif args.command == 'ledger':
            _, _, state = brief.state_for(args.trader)
            print(brief.ledger(state, args.line, args.mechanism))
        elif args.command == 'profile':
            print(brief.profile_view(args.trader, args.line or 'merge'), end='')
        else:
            _, _, state = brief.state_for(args.trader)
            if state['active_round']:
                print('继续轮次：' + json.dumps(state['rounds'][state['active_round']], ensure_ascii=False))
            else:
                print(f"{args.trader}：{state['current_version']}，无进行中轮次。")
                print('运行 brief 和 profile 查看摘要与档案约束；轮次命令尚待 R3 实现。')
                for path in brief.design_sources():
                    print(f'{path.relative_to(adopt.ROOT)}：{path.stat().st_size} 字节')
    except (ValueError, OSError, KeyError) as exc:
        parser.exit(1, f'错误：{exc}\n')


if __name__ == '__main__':
    main()
