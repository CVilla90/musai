"""Run an approved messaging campaign with one sequential, in-memory browser session.

python -m musai.messaging.cli --campaign scratchpad/my_campaign.json          # dry run
python -m musai.messaging.cli --campaign scratchpad/my_campaign.json --apply  # real send
Add --only-me for production tests. Never use student recipients for a test campaign.
"""
import argparse
import json
from pathlib import Path

from musai.automation.messaging import MessagingRefused, MessagingSession, body_hash, send_message
from musai.config import settings


def load_campaign(path, *, only_me=False):
    data = json.loads(Path(path).read_text(encoding='utf-8-sig'))
    if not isinstance(data, dict) or not isinstance(data.get('body'), str) or not data['body'].strip():
        raise MessagingRefused('La campaña necesita un mensaje.')
    courses = data.get('courses')
    if not isinstance(courses, list) or not courses:
        raise MessagingRefused('La campaña necesita al menos un grupo.')
    seen = set()
    for course in courses:
        if not isinstance(course, dict):
            raise MessagingRefused('Cada grupo debe incluir su id de Moodle y su roster.')
        idc = str(course.get('idc') or '')
        if not idc.isascii() or not idc.isdigit() or int(idc) <= 0:
            raise MessagingRefused('Los ids de los grupos deben ser válidos y no repetirse.')
        idc = str(int(idc))
        if idc in seen:
            raise MessagingRefused('Los ids de los grupos deben ser válidos y no repetirse.')
        seen.add(idc)
        course['idc'] = idc
        roster = course.get('expected_matriculas')
        if not only_me and (not isinstance(roster, list) or not roster
                            or not all(isinstance(m, str) and m.isascii() and m.isdigit() for m in roster)
                            or len(roster) != len(set(roster))):
            raise MessagingRefused(f'El grupo {idc} necesita un roster válido y sin duplicados.')
    return data


def _audit(idc, body, purpose, result):
    from sqlmodel import Session
    from musai.audit import log
    from musai.config import settings
    from musai.db import engine
    with Session(engine) as session:
        log(session, 'messages.campaign.result', actor=result.get('as_user') or settings.owner_email,
            target=f'moodle:{idc}', env='prod', dry_run=result['dry_run'],
            detail={'purpose': purpose, 'body_hash': body_hash(body),
                    **{k: result.get(k) for k in ('ok', 'only_me', 'transport', 'elapsed_seconds',
                           'attempted_at', 'sent_at', 'moodle_count', 'delivery_unknown', 'delivery_results', 'error')}})
        session.commit()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--campaign', required=True, type=Path)
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--only-me', action='store_true')
    parser.add_argument('--again', action='store_true', help='Repeat only a previously confirmed successful send')
    args = parser.parse_args(argv)
    # Validate every target before opening a browser or starting the first group.
    campaign = load_campaign(args.campaign, only_me=args.only_me)
    previous_dry_run = settings.dry_run
    if args.apply:
        settings.dry_run = False  # Process-local; never edits .env.
    try:
        with MessagingSession() as session:
            for course in campaign['courses']:
                result = send_message(idc=course['idc'], body=campaign['body'],
                    expected_matriculas=[] if args.only_me else course['expected_matriculas'],
                    only_me=args.only_me, dry_run=not args.apply, session=session,
                    group_label=course.get('group_label', course['idc']), again=args.again)
                _audit(course['idc'], campaign['body'], campaign.get('purpose', 'aviso'), result)
                print(json.dumps({'group': course.get('group_label', course['idc']),
                                  **{k: result.get(k) for k in ('ok', 'dry_run', 'only_me', 'moodle_count',
                                         'elapsed_seconds', 'delivery_unknown', 'error')}}, ensure_ascii=False), flush=True)
                if result.get('ok') is not True:
                    return 1  # Stop; never repeat a group or switch transports after dispatch.
        return 0
    finally:
        settings.dry_run = previous_dry_run


if __name__ == '__main__':
    raise SystemExit(main())
