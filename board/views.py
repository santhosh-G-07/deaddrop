from pathlib import Path
import base64
import json
import os
import re
import uuid
from urllib.parse import quote

from django.conf import settings
from django.core.files.storage import FileSystemStorage
from django.db import transaction
from django.db.models import F
from django.http import FileResponse, Http404, HttpResponse, JsonResponse
from django.shortcuts import redirect, render
from django.utils import timezone
from django.urls import reverse

from .models import Message, PushSubscription, Room, RoomAsset, RoomVisit, Task, TaskUpdate
from dotenv import load_dotenv

try:
    from cryptography.hazmat.primitives import serialization
    from py_vapid import Vapid01
    from pywebpush import WebPushException, webpush
except Exception:
    Vapid01 = None
    webpush = None
    WebPushException = Exception
    serialization = None

load_dotenv()

MASTER_CODE = os.getenv('MASTER_CODE', '7777')
UPLOAD_ROOT = Path(settings.BASE_DIR) / '.tmp' / 'room_uploads'
MAX_ASSET_SIZE_BYTES = 100 * 1024 * 1024  # 100 MB
PUSH_KEY_DIR = Path(settings.BASE_DIR) / '.tmp'
PUSH_PRIVATE_KEY_FILE = PUSH_KEY_DIR / 'vapid_private.pem'
PUSH_PUBLIC_KEY_FILE = PUSH_KEY_DIR / 'vapid_public.pem'
PUSH_SUBJECT = os.getenv('VAPID_SUBJECT', 'mailto:workspace@local.dev')


def parse_member_names(raw_members):
    """Convert comma/newline separated member names to a clean unique list."""
    members = []
    seen = set()

    for part in re.split(r'[\n,]+', raw_members or ''):
        name = part.strip()
        if not name:
            continue

        normalized = name.casefold()
        if normalized in seen:
            continue

        members.append(name[:100])
        seen.add(normalized)

    return members[:20]


def ensure_vapid_keypair():
    """Ensure local VAPID PEM keys exist and return them."""
    if Vapid01 is None or serialization is None:
        return None, None

    PUSH_KEY_DIR.mkdir(parents=True, exist_ok=True)

    if not PUSH_PRIVATE_KEY_FILE.exists() or not PUSH_PUBLIC_KEY_FILE.exists():
        vapid = Vapid01()
        vapid.generate_keys()
        vapid.save_key(str(PUSH_PRIVATE_KEY_FILE))
        vapid.save_public_key(str(PUSH_PUBLIC_KEY_FILE))

    private_pem = PUSH_PRIVATE_KEY_FILE.read_text(encoding='utf-8')
    public_pem = PUSH_PUBLIC_KEY_FILE.read_bytes()
    return private_pem, public_pem


def build_application_server_key(public_pem):
    """Convert PEM public key to browser applicationServerKey (base64url)."""
    if serialization is None:
        return ''

    public_key = serialization.load_pem_public_key(public_pem)
    raw_key = public_key.public_bytes(
        encoding=serialization.Encoding.X962,
        format=serialization.PublicFormat.UncompressedPoint,
    )
    return base64.urlsafe_b64encode(raw_key).decode('ascii').rstrip('=')


def get_push_config():
    """Load push config with generated local VAPID keys."""
    if webpush is None or Vapid01 is None or serialization is None:
        return {
            'enabled': False,
            'error': 'Push dependencies unavailable',
        }

    private_pem, public_pem = ensure_vapid_keypair()
    if not private_pem or not public_pem:
        return {
            'enabled': False,
            'error': 'Unable to prepare VAPID keys',
        }

    return {
        'enabled': True,
        'private_key': private_pem,
        'public_key': build_application_server_key(public_pem),
        'claims': {'sub': PUSH_SUBJECT},
    }


def clean_room_code(room_code):
    """Normalize room code for disk folder use."""
    return re.sub(r'[^A-Za-z0-9._-]+', '_', room_code or '').strip('_') or 'room'


def get_upload_storage(room_code):
    """Build/create per-room storage path."""
    room_folder = UPLOAD_ROOT / clean_room_code(room_code)
    room_folder.mkdir(parents=True, exist_ok=True)
    return FileSystemStorage(location=str(room_folder))


def resolve_asset_path(relative_path):
    """Resolve an asset path and keep it inside upload root."""
    root_path = UPLOAD_ROOT.resolve()
    target_path = (root_path / relative_path).resolve()

    if root_path not in target_path.parents and target_path != root_path:
        raise Http404('Invalid file path')

    return target_path


def serialize_asset(asset):
    return {
        'id': asset.id,
        'name': asset.original_name,
        'size_bytes': asset.size_bytes,
        'uploaded_at': asset.uploaded_at.isoformat(),
        'last_downloaded_at': asset.last_downloaded_at.isoformat() if asset.last_downloaded_at else None,
        'download_count': asset.download_count,
        'download_url': reverse('download_asset', args=[asset.id]),
        'is_zip': asset.original_name.lower().endswith('.zip'),
    }


def serialize_chat_message(message, current_member):
    is_own_message = bool(current_member) and message.sender_name == current_member
    sender_label = 'YOU' if is_own_message else (message.sender_name or 'UNKNOWN')
    reply_data = None

    if message.reply_to:
        if current_member and message.reply_to.sender_name == current_member:
            reply_sender_label = 'YOU'
        else:
            reply_sender_label = message.reply_to.sender_name or 'UNKNOWN'

        reply_data = {
            'sender_label': reply_sender_label,
            'text': message.reply_to.text,
        }

    return {
        'id': message.id,
        'sender_label': sender_label,
        'text': message.text,
        'created_at': message.created_at.isoformat(),
        'edited': bool(message.edited_at),
        'is_own_message': is_own_message,
        'reply_to': reply_data,
    }


def parse_json_body(request):
    """Parse JSON request body safely."""
    try:
        return json.loads((request.body or b'{}').decode('utf-8'))
    except (ValueError, UnicodeDecodeError):
        return {}


def build_push_payload(room, message):
    sender = message.sender_name or 'Unknown'
    preview = (message.text or '').strip()
    if len(preview) > 120:
        preview = preview[:120] + '...'

    return {
        'title': room.name or 'New message',
        'body': f"{sender}: {preview}" if preview else f"{sender} sent a message",
        'room_code': room.code,
        'url': '/board/',
        'message_id': message.id,
    }


def send_push_for_message(room, message, sender_session_key):
    """Send web push notifications to room subscribers except sender session."""
    push_config = get_push_config()
    if not push_config.get('enabled'):
        return

    subscriptions = PushSubscription.objects.filter(room_code=room.code)
    if sender_session_key:
        subscriptions = subscriptions.exclude(session_key=sender_session_key)

    payload = json.dumps(build_push_payload(room, message))
    now = timezone.now()

    for subscription in subscriptions:
        try:
            webpush(
                subscription_info={
                    'endpoint': subscription.endpoint,
                    'keys': {
                        'p256dh': subscription.p256dh_key,
                        'auth': subscription.auth_key,
                    },
                },
                data=payload,
                vapid_private_key=push_config['private_key'],
                vapid_claims=push_config['claims'],
                ttl=45,
            )
            subscription.last_push_at = now
            subscription.save(update_fields=['last_push_at', 'updated_at'])
        except WebPushException as exc:
            status_code = getattr(getattr(exc, 'response', None), 'status_code', None)
            if status_code in {404, 410}:
                subscription.delete()


def get_selected_member(request, room):
    """Get the selected member for this room from the current request only."""
    selected_member = request.GET.get('member', '').strip()

    if selected_member and selected_member in room.members:
        return selected_member

    return ''


def landing(request):
    """UPSC educational article landing page"""
    return render(request, 'board/landing.html')


def service_worker(request):
    """Serve service worker at root scope."""
    response = render(request, 'board/sw.js', content_type='application/javascript')
    response['Cache-Control'] = 'no-cache, no-store, must-revalidate'
    return response


def push_public_key(request):
    """Expose applicationServerKey for browser push subscription."""
    push_config = get_push_config()
    if not push_config.get('enabled'):
        return JsonResponse({
            'success': False,
            'error': push_config.get('error', 'Push is not configured'),
        })

    return JsonResponse({
        'success': True,
        'public_key': push_config['public_key'],
    })


def push_subscribe(request):
    """Store/refresh a browser push subscription for the active room."""
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Invalid request method'}, status=405)

    if not request.session.get('authenticated'):
        return JsonResponse({'success': False, 'error': 'Not authenticated'}, status=403)

    payload = parse_json_body(request)
    subscription = payload.get('subscription') or {}
    keys = subscription.get('keys') or {}

    endpoint = subscription.get('endpoint', '').strip()
    p256dh_key = keys.get('p256dh', '').strip()
    auth_key = keys.get('auth', '').strip()
    room_code = (payload.get('room_code') or request.session.get('room_code') or '').strip()
    member_name = (payload.get('member_name') or '').strip()[:100]

    if not endpoint or not p256dh_key or not auth_key:
        return JsonResponse({'success': False, 'error': 'Invalid subscription payload'}, status=400)

    if not room_code:
        return JsonResponse({'success': False, 'error': 'Room missing'}, status=400)

    if not request.session.session_key:
        request.session.create()

    PushSubscription.objects.update_or_create(
        endpoint=endpoint,
        defaults={
            'room_code': room_code,
            'p256dh_key': p256dh_key,
            'auth_key': auth_key,
            'session_key': request.session.session_key or '',
            'member_name': member_name,
            'user_agent': (request.META.get('HTTP_USER_AGENT', '') or '')[:255],
        }
    )

    return JsonResponse({'success': True})


def push_unsubscribe(request):
    """Remove browser push subscription."""
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Invalid request method'}, status=405)

    if not request.session.get('authenticated'):
        return JsonResponse({'success': False, 'error': 'Not authenticated'}, status=403)

    payload = parse_json_body(request)
    endpoint = (payload.get('endpoint') or '').strip()

    if endpoint:
        PushSubscription.objects.filter(endpoint=endpoint).delete()
    else:
        session_key = request.session.session_key or ''
        room_code = request.session.get('room_code', '')
        PushSubscription.objects.filter(session_key=session_key, room_code=room_code).delete()

    return JsonResponse({'success': True})


def get_room_list(request):
    """Get list of all rooms with unread counts for current session"""
    if not request.session.session_key:
        request.session.create()
    
    session_key = request.session.session_key
    rooms = Room.objects.all()
    
    room_data = []
    for room in rooms:
        try:
            visit = RoomVisit.objects.get(room_code=room.code, session_key=session_key)
            last_visit = visit.last_visit
        except RoomVisit.DoesNotExist:
            last_visit = None
        
        if last_visit:
            if room.room_type == 'chat':
                unread_count = Message.objects.filter(
                    room_code=room.code,
                    created_at__gt=last_visit
                ).count()
            else:  # task room
                unread_count = TaskUpdate.objects.filter(
                    task__room_code=room.code,
                    created_at__gt=last_visit
                ).count()
        else:
            if room.room_type == 'chat':
                unread_count = Message.objects.filter(room_code=room.code).count()
            else:
                unread_count = TaskUpdate.objects.filter(task__room_code=room.code).count()
        
        last_message = None
        if room.room_type == 'chat':
            last_msg = Message.objects.filter(room_code=room.code).last()
            if last_msg:
                last_message = last_msg.created_at.isoformat()
        else:
            last_task = Task.objects.filter(room_code=room.code).last()
            if last_task:
                last_message = last_task.updated_at.isoformat()
        
        room_data.append({
            'code': room.code,
            'name': room.name,
            'room_type': room.room_type,
            'unread_count': unread_count,
            'last_message_time': last_message,
            'created_at': room.created_at.isoformat()
        })
    
    return JsonResponse({'rooms': room_data})


def validate_code(request):
    """Validate room code and check if master code needed for new rooms"""
    if request.method == 'POST':
        code = request.POST.get('code', '').strip()
        master = request.POST.get('master', '').strip()
        room_name = request.POST.get('room_name', '').strip()
        room_type = request.POST.get('room_type', 'chat').strip()
        room_members = parse_member_names(request.POST.get('room_members', ''))
        
        if not code or len(code) < 4:
            return JsonResponse({'success': False, 'error': 'Code too short'})
        
        try:
            room = Room.objects.get(code=code)
            request.session['authenticated'] = True
            request.session['room_code'] = code
            request.session['room_type'] = room.room_type
            return JsonResponse({
                'success': True,
                'exists': True,
                'room_type': room.room_type,
                'room_name': room.name,
                'members': room.members,
                'needs_members_setup': room.room_type == 'chat' and not room.members,
            })
        except Room.DoesNotExist:
            if master != MASTER_CODE:
                return JsonResponse({
                    'success': False,
                    'error': 'Master code required for new room',
                    'need_master': True
                })

            if not room_name:
                room_name = f"Room {code}"

            if room_type == 'chat' and not room_members:
                return JsonResponse({
                    'success': False,
                    'error': 'Add at least one member name',
                })

            try:
                room = Room.objects.create(
                    code=code,
                    name=room_name,
                    room_type=room_type,
                    members=room_members
                )
            except Exception:
                return JsonResponse({
                    'success': False,
                    'error': 'Room setup is out of date. Run migrate once, then try again.',
                }, status=500)

            request.session['authenticated'] = True
            request.session['room_code'] = code
            request.session['room_type'] = room_type
            return JsonResponse({
                'success': True,
                'exists': False,
                'created': True,
                'room_type': room_type,
                'room_name': room.name,
                'members': room.members,
                'needs_members_setup': room.room_type == 'chat' and not room.members,
            })
        except Exception:
            return JsonResponse({
                'success': False,
                'error': 'Room data is out of date. Run migrate once, then try again.',
            }, status=500)
    
    return JsonResponse({'success': False})


def update_room_members(request):
    """Update the member list for an existing room."""
    if request.method == 'POST':
        room_code = request.POST.get('room_code', '').strip()
        members = parse_member_names(request.POST.get('room_members', ''))

        if not room_code:
            return JsonResponse({'success': False, 'error': 'Missing room code'})

        if not members:
            return JsonResponse({'success': False, 'error': 'Add at least one member name'})

        try:
            room = Room.objects.get(code=room_code)
            room.members = members
            room.save(update_fields=['members'])
            return JsonResponse({'success': True, 'members': room.members, 'room_name': room.name})
        except Room.DoesNotExist:
            return JsonResponse({'success': False, 'error': 'Room not found'})
        except Exception:
            return JsonResponse({
                'success': False,
                'error': 'Room data is out of date. Run migrate once, then try again.',
            }, status=500)

    return JsonResponse({'success': False})


def update_room_name(request):
    """Update room name"""
    if request.method == 'POST':
        room_code = request.POST.get('room_code', '').strip()
        new_name = request.POST.get('new_name', '').strip()
        
        if not room_code or not new_name:
            return JsonResponse({'success': False, 'error': 'Missing data'})
        
        try:
            room = Room.objects.get(code=room_code)
            room.name = new_name
            room.save()
            return JsonResponse({'success': True})
        except Room.DoesNotExist:
            return JsonResponse({'success': False, 'error': 'Room not found'})
    
    return JsonResponse({'success': False})


def update_room_code(request):
    """Update a room code and move its related records."""
    if request.method == 'POST':
        old_code = request.POST.get('old_code', '').strip()
        new_code = request.POST.get('new_code', '').strip()
        master = request.POST.get('master', '').strip()

        if not old_code or not new_code:
            return JsonResponse({'success': False, 'error': 'Missing room code'})

        if len(new_code) < 4:
            return JsonResponse({'success': False, 'error': 'New code must be at least 4 characters'})

        if master != MASTER_CODE:
            return JsonResponse({
                'success': False,
                'error': 'Master code required to change room code',
                'need_master': True
            })

        if old_code == new_code:
            return JsonResponse({'success': True, 'new_code': new_code})

        if Room.objects.filter(code=new_code).exists():
            return JsonResponse({'success': False, 'error': 'That room code is already in use'})

        try:
            with transaction.atomic():
                room = Room.objects.select_for_update().get(code=old_code)
                Message.objects.filter(room_code=old_code).update(room_code=new_code)
                Task.objects.filter(room_code=old_code).update(room_code=new_code)
                RoomVisit.objects.filter(room_code=old_code).update(room_code=new_code)
                PushSubscription.objects.filter(room_code=old_code).update(room_code=new_code)
                room.code = new_code
                room.save(update_fields=['code'])

            if request.session.get('room_code') == old_code:
                request.session['room_code'] = new_code

            return JsonResponse({'success': True, 'new_code': new_code})
        except Room.DoesNotExist:
            return JsonResponse({'success': False, 'error': 'Room not found'})

    return JsonResponse({'success': False})


def delete_room(request):
    """Delete a room and all records stored under it."""
    if request.method == 'POST':
        room_code = request.POST.get('room_code', '').strip()

        if not room_code:
            return JsonResponse({'success': False, 'error': 'Missing room code'})

        try:
            with transaction.atomic():
                room = Room.objects.get(code=room_code)
                Message.objects.filter(room_code=room_code).delete()
                RoomVisit.objects.filter(room_code=room_code).delete()
                Task.objects.filter(room_code=room_code).delete()
                PushSubscription.objects.filter(room_code=room_code).delete()
                room.delete()

            if request.session.get('room_code') == room_code:
                request.session.pop('room_code', None)
                request.session.pop('room_type', None)
                request.session.pop('authenticated', None)

            return JsonResponse({'success': True})
        except Room.DoesNotExist:
            return JsonResponse({'success': False, 'error': 'Room not found'})

    return JsonResponse({'success': False})


def asset_list(request):
    """Return uploaded files and recent downloads for the current room."""
    if not request.session.get('authenticated'):
        return JsonResponse({'success': False, 'error': 'Not authenticated'}, status=403)

    room_code = request.session.get('room_code')
    if not room_code:
        return JsonResponse({'success': False, 'error': 'Room missing'}, status=400)

    assets = RoomAsset.objects.filter(room_code=room_code).order_by('-uploaded_at')[:20]
    recent_downloads = RoomAsset.objects.filter(
        room_code=room_code,
        last_downloaded_at__isnull=False
    ).order_by('-last_downloaded_at')[:8]
    recent_archives = RoomAsset.objects.filter(
        room_code=room_code,
        last_downloaded_at__isnull=False,
        original_name__iendswith='.zip'
    ).order_by('-last_downloaded_at', '-uploaded_at')[:8]

    return JsonResponse({
        'success': True,
        'assets': [serialize_asset(asset) for asset in assets],
        'recent_downloads': [serialize_asset(asset) for asset in recent_downloads],
        'recent_archives': [serialize_asset(asset) for asset in recent_archives],
    })


def upload_asset(request):
    """Upload a file for the active room."""
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Invalid request method'}, status=405)

    if not request.session.get('authenticated'):
        return JsonResponse({'success': False, 'error': 'Not authenticated'}, status=403)

    room_code = request.session.get('room_code')
    if not room_code:
        return JsonResponse({'success': False, 'error': 'Room missing'}, status=400)

    uploaded_file = request.FILES.get('asset_file')
    if not uploaded_file:
        return JsonResponse({'success': False, 'error': 'Choose a file first'}, status=400)

    if uploaded_file.size > MAX_ASSET_SIZE_BYTES:
        return JsonResponse({
            'success': False,
            'error': 'File too large (max 100 MB)',
        }, status=400)

    original_name = Path(uploaded_file.name).name[:255]
    suffix = Path(original_name).suffix[:20]
    stored_name = f"{uuid.uuid4().hex}{suffix}"
    room_folder = clean_room_code(room_code)
    storage = get_upload_storage(room_code)
    saved_name = storage.save(stored_name, uploaded_file)
    relative_path = str(Path(room_folder) / saved_name).replace('\\', '/')

    if not request.session.session_key:
        request.session.create()

    asset = RoomAsset.objects.create(
        room_code=room_code,
        original_name=original_name,
        stored_name=saved_name,
        relative_path=relative_path,
        uploaded_by_session_key=request.session.session_key or '',
        uploaded_by_member=request.POST.get('sender_name', '').strip()[:100],
        size_bytes=uploaded_file.size,
    )

    return JsonResponse({
        'success': True,
        'asset': serialize_asset(asset),
    })


def download_asset(request, asset_id):
    """Download a stored room asset and mark it as recently downloaded."""
    if not request.session.get('authenticated'):
        raise Http404('Not authenticated')

    room_code = request.session.get('room_code')
    if not room_code:
        raise Http404('Room missing')

    try:
        asset = RoomAsset.objects.get(id=asset_id, room_code=room_code)
    except RoomAsset.DoesNotExist as exc:
        raise Http404('File not found') from exc

    absolute_path = resolve_asset_path(asset.relative_path)
    if not absolute_path.exists() or not absolute_path.is_file():
        raise Http404('File not found')

    RoomAsset.objects.filter(id=asset.id).update(
        last_downloaded_at=timezone.now(),
        download_count=F('download_count') + 1
    )

    return FileResponse(
        open(absolute_path, 'rb'),
        as_attachment=True,
        filename=asset.original_name,
    )


def message_updates(request):
    """Return new messages for the active room after a given id."""
    if not request.session.get('authenticated'):
        return JsonResponse({'success': False, 'error': 'Not authenticated'}, status=403)

    room_code = request.session.get('room_code')
    room_type = request.session.get('room_type', 'chat')

    if not room_code or room_type != 'chat':
        return JsonResponse({'success': False, 'error': 'Room unavailable'}, status=400)

    try:
        room = Room.objects.get(code=room_code)
    except Room.DoesNotExist:
        return JsonResponse({'success': False, 'error': 'Room not found'}, status=404)

    current_member = request.GET.get('member', '').strip()
    if current_member not in room.members:
        current_member = ''

    try:
        after_id = int(request.GET.get('after_id', '0'))
    except (TypeError, ValueError):
        after_id = 0

    after_id = max(after_id, 0)

    from datetime import timedelta
    last_24_hours = timezone.now() - timedelta(hours=24)

    base_queryset = Message.objects.select_related('reply_to').filter(
        room_code=room_code,
        created_at__gte=last_24_hours
    ).order_by('id')

    updates_queryset = base_queryset
    if after_id:
        updates_queryset = updates_queryset.filter(id__gt=after_id)

    updates = list(updates_queryset[:120])
    latest = base_queryset.order_by('-id').first()
    latest_id = latest.id if latest else after_id

    return JsonResponse({
        'success': True,
        'latest_id': latest_id,
        'messages': [serialize_chat_message(message, current_member) for message in updates],
    })


def board(request):
    """Main message board - shows messages from last 24 hours only"""
    if not request.session.get('authenticated'):
        return redirect('landing')
    
    room_code = request.session.get('room_code')
    room_type = request.session.get('room_type', 'chat')
    
    if not room_code:
        return redirect('landing')
    
    # Redirect to task board if it's a task room
    if room_type == 'task':
        return redirect('task_board')
    
    room, created = Room.objects.get_or_create(
        code=room_code,
        defaults={'name': f'Room {room_code}', 'room_type': 'chat', 'members': []}
    )

    if not request.session.session_key:
        request.session.create()

    current_session_key = request.session.session_key
    current_member = get_selected_member(request, room)
    
    if request.method == 'POST':
        action = request.POST.get('action', 'create').strip()
        text = request.POST.get('text', '').strip()
        message_id = request.POST.get('message_id', '').strip()
        reply_to_id = request.POST.get('reply_to_id', '').strip()
        selected_member = request.POST.get('sender_name', '').strip() or current_member

        if text and selected_member in room.members:
            created_message = None
            if action == 'edit' and message_id:
                try:
                    message = Message.objects.get(
                        id=message_id,
                        room_code=room_code,
                        sender_name=selected_member
                    )
                    message.text = text
                    message.edited_at = timezone.now()
                    message.save(update_fields=['text', 'edited_at'])
                except Message.DoesNotExist:
                    pass
            else:
                reply_to = None
                if reply_to_id:
                    reply_to = Message.objects.filter(
                        id=reply_to_id,
                        room_code=room_code
                    ).first()

                created_message = Message.objects.create(
                    room_code=room_code,
                    sender_session_key=current_session_key,
                    sender_name=selected_member,
                    text=text,
                    reply_to=reply_to
                )

            if created_message:
                send_push_for_message(room, created_message, current_session_key)

            redirect_member = selected_member if selected_member in room.members else ''
            if redirect_member:
                return redirect(f"{reverse('board')}?member={quote(redirect_member)}")
            return redirect('board')
    
    from datetime import timedelta
    last_24_hours = timezone.now() - timedelta(hours=24)
    messages = list(Message.objects.select_related('reply_to').filter(
        room_code=room_code,
        created_at__gte=last_24_hours
    ))

    for message in messages:
        message.is_own_message = bool(current_member) and message.sender_name == current_member
        message.sender_label = 'YOU' if message.is_own_message else (message.sender_name or 'UNKNOWN')
        if message.reply_to:
            if current_member and message.reply_to.sender_name == current_member:
                message.reply_sender_label = 'YOU'
            else:
                message.reply_sender_label = message.reply_to.sender_name or 'UNKNOWN'

    recent_assets = list(RoomAsset.objects.filter(room_code=room_code).order_by('-uploaded_at')[:20])
    recent_downloads = list(
        RoomAsset.objects.filter(
            room_code=room_code,
            last_downloaded_at__isnull=False
        ).order_by('-last_downloaded_at')[:8]
    )
    recent_archives = list(
        RoomAsset.objects.filter(
            room_code=room_code,
            last_downloaded_at__isnull=False,
            original_name__iendswith='.zip'
        ).order_by('-last_downloaded_at', '-uploaded_at')[:8]
    )
    
    RoomVisit.objects.update_or_create(
        room_code=room_code,
        session_key=current_session_key,
        defaults={'last_visit': timezone.now()}
    )
    
    context = {
        'messages': messages,
        'room_code': room_code,
        'room_name': room.name,
        'room_members': room.members,
        'current_member': current_member,
        'needs_member_choice': bool(room.members and not current_member),
        'needs_member_setup': room.room_type == 'chat' and not room.members,
        'recent_assets': recent_assets,
        'recent_downloads': recent_downloads,
        'recent_archives': recent_archives,
    }
    return render(request, 'board/board.html', context)


def task_board(request):
    """Task management board - tasks stay forever"""
    if not request.session.get('authenticated'):
        return redirect('landing')
    
    room_code = request.session.get('room_code')
    if not room_code:
        return redirect('landing')
    
    try:
        room, created = Room.objects.get_or_create(
            code=room_code,
            defaults={'name': f'Room {room_code}', 'room_type': 'task'}
        )
        
        # Get all tasks grouped by due date
        tasks = Task.objects.filter(room_code=room_code).order_by('-created_at')
        
        if not request.session.session_key:
            request.session.create()
        
        RoomVisit.objects.update_or_create(
            room_code=room_code,
            session_key=request.session.session_key,
            defaults={'last_visit': timezone.now()}
        )
        
        context = {
            'tasks': tasks,
            'room_code': room_code,
            'room_name': room.name,
        }
        return render(request, 'board/task_board.html', context)
    except Exception as e:
        # Return error message for debugging
        return HttpResponse(f"Error: {str(e)}", status=500)


def create_task(request):
    """Create a new task"""
    if request.method == 'POST':
        room_code = request.session.get('room_code')
        if not room_code:
            return JsonResponse({'success': False, 'error': 'Not authenticated'})
        
        title = request.POST.get('title', '').strip()
        description = request.POST.get('description', '').strip()
        priority = request.POST.get('priority', 'medium')
        due_date = request.POST.get('due_date', '')
        
        if not title:
            return JsonResponse({'success': False, 'error': 'Title required'})
        
        task = Task.objects.create(
            room_code=room_code,
            title=title,
            description=description,
            priority=priority,
            due_date=due_date if due_date else None
        )
        
        return JsonResponse({'success': True, 'task_id': task.id})
    
    return JsonResponse({'success': False})


def update_task_status(request):
    """Update task status"""
    if request.method == 'POST':
        task_id = request.POST.get('task_id')
        status = request.POST.get('status')
        
        try:
            task = Task.objects.get(id=task_id)
            task.status = status
            task.save()
            return JsonResponse({'success': True})
        except Task.DoesNotExist:
            return JsonResponse({'success': False, 'error': 'Task not found'})
    
    return JsonResponse({'success': False})


def add_task_update(request):
    """Add update/comment to task"""
    if request.method == 'POST':
        task_id = request.POST.get('task_id')
        text = request.POST.get('text', '').strip()
        
        if not text:
            return JsonResponse({'success': False, 'error': 'Text required'})
        
        try:
            task = Task.objects.get(id=task_id)
            TaskUpdate.objects.create(task=task, text=text)
            return JsonResponse({'success': True})
        except Task.DoesNotExist:
            return JsonResponse({'success': False, 'error': 'Task not found'})
    
    return JsonResponse({'success': False})


def check_new_messages(request):
    """Check for new messages in current room (for notifications)"""
    if not request.session.get('authenticated'):
        return JsonResponse({'has_new': False})
    
    room_code = request.session.get('room_code')
    if not room_code:
        return JsonResponse({'has_new': False})
    
    last_check = request.session.get('last_message_check')
    
    if last_check:
        from datetime import datetime
        last_check_time = datetime.fromisoformat(last_check)
        new_count = Message.objects.filter(
            room_code=room_code,
            created_at__gt=last_check_time
        ).count()
    else:
        new_count = 0
    
    request.session['last_message_check'] = timezone.now().isoformat()
    
    return JsonResponse({
        'has_new': new_count > 0,
        'count': new_count
    })


def logout_view(request):
    """Clear session and redirect to landing"""
    session_key = request.session.session_key
    if session_key:
        PushSubscription.objects.filter(session_key=session_key).delete()
    request.session.flush()
    return redirect('landing')
