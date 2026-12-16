"""Run a subset of unchanged full tasks and write a separate report."""
import csv
from dataclasses import replace
import sys
from .run import Run, read_json, CLASSES


def selected(run):
    if run.config.mode != 'full':
        raise ValueError('Expected full run')
    eps = tuple(e for e in run.config.eval_epsilons if e in (1, 4))
    if len(eps) != 2 or 10 not in run.config.eval_pgd_steps:
        raise ValueError('Selected tasks must belong to the original grid')
    return replace(run.config, eval_epsilons=eps, eval_pgd_steps=(10,))


def report(run):
    rows = []
    for name, path, _, primary in run.conditions():
        specs = [('clean', 'clean', 0., 0)] + [
            (protocol, kind, eps, steps)
            for protocol in ('common_transfer', 'adaptive')
            for eps in run.config.eval_epsilons
            for kind, steps in [('fgsm', 1), ('pgd', 10)]]
        for protocol, kind, eps, steps in specs:
            task, folder = run.task_description(name, path, protocol, kind, eps, steps)
            if not run.task_cached(task, folder):
                raise ValueError(f'Incomplete: {task}')
            data = read_json(folder / 'metrics.json')
            m = data['metrics']
            if m['n'] != len(run.parts['test']):
                raise ValueError('Unexpected sample count')
            rows.append(dict(condition=name, protocol=protocol, attack=kind,
                             epsilon_255=eps, pgd_steps=steps, primary_condition=primary,
                             n=m['n'], accuracy_percent=100*m['accuracy'], macro_f1=m['macro_f1'],
                             correct_to_wrong=data['correct_to_wrong'],
                             **{'recall_'+k:m['per_class_recall'][k] for k in CLASSES}))
    if len(rows) != 45:
        raise ValueError('Expected 45 tasks')
    with (run.root / 'summary_short.csv').open('w', newline='', encoding='utf-8') as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


if __name__ == '__main__':
    run = Run(sys.argv[1])
    # Keep full manifest and task identities. Only narrow the iteration lists.
    run.config = selected(run)
    run.guard()
    run.evaluate_common()
    run.evaluate()  # common tasks now cached
    report(run)
