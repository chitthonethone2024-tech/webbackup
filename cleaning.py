"""Resumable, sequential cleaning. Each deletion and refund is one user write."""
from copy import deepcopy
from threading import RLock
import re

try:
    from web.display_cache import invalidate_display
except ModuleNotFoundError:
    from display_cache import invalidate_display

_LOCK = RLock()
CLEAN_PRICES = {'common': 80, 'rare': 100, 'medium': 130,
                'legend': 150, 'legendary': 150, 'mythical': 180, 'divine': 250}


def clean_price(rarity):
    name = re.sub(r'[^a-z ]', '', str(rarity).lower()).strip()
    return CLEAN_PRICES.get(name, 0)


class Cleaning:
    def get_clean_show(self):
        if hasattr(self, '_settings'):
            return bool((self._settings.find_one({'_id': 'clean_config'}) or {}).get('show', False))
        return bool(self._load('clean_config').get('show', False))

    @invalidate_display
    def set_clean_show(self, show):
        if hasattr(self, '_settings'):
            self._settings.update_one({'_id': 'clean_config'}, {'$set': {'show': bool(show)}}, upsert=True)
        else:
            self._u('clean_config', {'show': bool(show)})

    def _clean_user(self, user_id, session=None):
        if hasattr(self, '_users'):
            return self._users.find_one({'id': user_id}, {'characters': 1, 'clean_job': 1}, session=session) or {}
        return deepcopy(self.get_user(user_id) or {})

    def _clean_save(self, user_id, before, job, characters=None, refund=0, session=None):
        if hasattr(self, '_users'):
            query = {'id': user_id, 'clean_job': before.get('clean_job')}
            changes = {'clean_job': job}
            if characters is not None:
                query['characters'] = before.get('characters', [])
                changes['characters'] = characters
            update = {'$set': changes}
            if refund:
                update['$inc'] = {'coins': refund}
            return bool(self._users.update_one(query, update, session=session).modified_count)
        users = self._load('users')
        user = users.get(str(user_id))
        if not user or user.get('clean_job') != before.get('clean_job'):
            return False
        user['clean_job'] = job
        if characters is not None:
            user['characters'] = characters
        user['coins'] = user.get('coins', 0) + refund
        self._u('users', users)
        return True

    def _clean_transaction(self, callback):
        if hasattr(self, '_users'):
            # The shared queue document fences every mutation, including handoff.
            # Mongo retries write conflicts; queue and wallet commit together.
            from pymongo.errors import DuplicateKeyError
            from pymongo.read_concern import ReadConcern
            from pymongo.write_concern import WriteConcern
            try:
                self._settings.update_one({'_id': 'clean_queue'},
                    {'$setOnInsert': {'entries': []}}, upsert=True)
            except DuplicateKeyError:
                pass  # Another worker initialized the same queue.
            with self._client.start_session() as session:
                return session.with_transaction(callback, read_concern=ReadConcern('snapshot'),
                                                write_concern=WriteConcern('majority'))
        with _LOCK:
            return callback(None)

    def _clean_queue(self, session=None):
        if hasattr(self, '_settings'):
            return self._settings.find_one({'_id': 'clean_queue'}, session=session) or {'entries': []}
        return deepcopy(self._load('clean_queue') or {'entries': []})

    def _save_clean_queue(self, queue, session=None):
        if hasattr(self, '_settings'):
            self._settings.replace_one({'_id': 'clean_queue'}, queue, session=session)
        else:
            self._u('clean_queue', queue)

    @staticmethod
    def _clean_view(user_id, job, queue):
        if not job:
            return None
        result = deepcopy(job)
        if job['done'] == len(job['items']):
            result.update(status='complete', position=0)
        else:
            entry = {'user_id': user_id, 'job_id': job['id']}
            entries = queue['entries']
            position = entries.index(entry) if entry in entries else len(entries)
            result.update(status='waiting' if position else 'processing', position=position)
        return result

    def get_clean_job(self, user_id):
        if hasattr(self, '_users'):
            job = (self._users.find_one({'id': user_id}, {'clean_job': 1}) or {}).get('clean_job')
        else:
            job = (self.get_user(user_id) or {}).get('clean_job')
        return self._clean_view(user_id, job, self._clean_queue())

    def prepare_clean_job(self, user_id, job_id, previous_id, selected):
        if not isinstance(selected, list) or not 1 <= len(selected) <= 100:
            raise ValueError('Select between 1 and 100 cards')
        def prepare(session):
            user = self._clean_user(user_id, session)
            previous = user.get('clean_job')
            queue = self._clean_queue(session)
            if previous and (previous['id'] == job_id or previous['done'] < len(previous['items'])):
                job = previous
            else:
                if (previous or {}).get('id') != previous_id:
                    raise ValueError('Collection changed. Refresh and select again.')
                available = list(user.get('characters', []))
                items = []
                for char_id in selected:
                    index = next((i for i, c in enumerate(available)
                                  if str(c.get('id')) == char_id and clean_price(c.get('rarity'))), None)
                    if index is None:
                        raise ValueError('Selected card is unavailable or cannot be cleaned')
                    char = available.pop(index)
                    items.append({'char_id': char_id, 'rarity': char.get('rarity'),
                                  'name': char.get('name', ''), 'refund': clean_price(char.get('rarity'))})
                job = {'id': job_id, 'items': items, 'done': 0, 'total_refund': 0,
                       'results': []}
                if not self._clean_save(user_id, user, job, session=session):
                    raise ValueError('Collection changed. Refresh and try again.')
            entry = {'user_id': user_id, 'job_id': job['id']}
            if job['done'] < len(job['items']) and entry not in queue['entries']:
                queue['entries'].append(entry)
                self._save_clean_queue(queue, session)
            return self._clean_view(user_id, job, queue)
        return self._clean_transaction(prepare)

    def step_clean_job(self, user_id, job_id, index):
        def step(session):
            own = self._clean_user(user_id, session).get('clean_job')
            if not own or own['id'] != job_id:
                raise ValueError('Cleaning batch has changed. Refresh the page.')
            queue = self._clean_queue(session)
            if index < own['done'] or own['done'] == len(own['items']):
                return self._clean_view(user_id, own, queue)
            if index != own['done']:
                raise ValueError('Wait for the previous card to finish')
            entry = {'user_id': user_id, 'job_id': job_id}
            if entry not in queue['entries']:
                # Resume batches created before the shared queue was deployed.
                queue['entries'].append(entry)
                self._save_clean_queue(queue, session)
            head = queue['entries'][0]
            user = self._clean_user(head['user_id'], session)
            job = deepcopy(user.get('clean_job'))
            if not job or job['id'] != head['job_id'] or job['done'] == len(job['items']):
                queue['entries'].pop(0)  # Recover an externally deleted account/checkpoint.
                self._save_clean_queue(queue, session)
            else:
                # Any waiting browser can tick the head, even if its owner disconnects.
                # Only this already-confirmed batch is processed; no head data is exposed.
                item = job['items'][job['done']]
                chars = list(user.get('characters', []))
                target = next((i for i, c in enumerate(chars)
                               if str(c.get('id')) == item['char_id'] and c.get('rarity') == item['rarity']), None)
                refund = 0
                if target is not None:
                    chars.pop(target)
                    refund = item['refund']
                job['results'].append({'char_id': item['char_id'], 'refund': refund,
                                       'status': 'cleaned' if refund else 'unavailable'})
                job['done'] += 1
                job['total_refund'] += refund
                if not self._clean_save(head['user_id'], user, job, chars, refund, session=session):
                    raise ValueError('Collection is busy. Please retry this card.')
                if job['done'] == len(job['items']):
                    queue['entries'].pop(0)
                self._save_clean_queue(queue, session)
                if head == entry:
                    own = job
            return self._clean_view(user_id, own, queue)
        return self._clean_transaction(step)
