"""Run the actual lab verification separately from unit tests."""
from nssa.intent import load
from nssa.runner import verify


if __name__ == '__main__':
    result = verify(load(), print)
    print('Run:', result['run_id'])
    raise SystemExit(0 if result['status'] == 'passed' else 1)
