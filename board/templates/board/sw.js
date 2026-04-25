self.addEventListener('install', (event) => {
    event.waitUntil(self.skipWaiting());
});

self.addEventListener('activate', (event) => {
    event.waitUntil(self.clients.claim());
});

function readPushPayload(event) {
    if (!event.data) {
        return {};
    }

    try {
        return event.data.json();
    } catch (error) {
        return {
            title: 'Workspace',
            body: event.data.text() || 'New message',
            url: '/board/',
        };
    }
}

self.addEventListener('push', (event) => {
    const payload = readPushPayload(event);

    event.waitUntil((async () => {
        const clients = await self.clients.matchAll({
            type: 'window',
            includeUncontrolled: true,
        });

        let hasVisibleBoardClient = false;
        for (const client of clients) {
            if (client.visibilityState === 'visible' && client.url.includes('/board')) {
                hasVisibleBoardClient = true;
            }
            client.postMessage({
                type: 'workspace_push',
                payload,
            });
        }

        if (!hasVisibleBoardClient) {
            await self.registration.showNotification(payload.title || 'Workspace', {
                body: payload.body || 'New message',
                tag: payload.tag || `room-${payload.room_code || 'chat'}`,
                renotify: true,
                data: {
                    url: payload.url || '/board/',
                },
            });
        }
    })());
});

self.addEventListener('notificationclick', (event) => {
    event.notification.close();
    const targetUrl = (event.notification.data && event.notification.data.url) || '/board/';

    event.waitUntil((async () => {
        const clients = await self.clients.matchAll({
            type: 'window',
            includeUncontrolled: true,
        });

        for (const client of clients) {
            if ('focus' in client) {
                if (client.url.includes('/board')) {
                    await client.focus();
                    if ('navigate' in client) {
                        await client.navigate(targetUrl);
                    }
                    return;
                }
            }
        }

        if (self.clients.openWindow) {
            await self.clients.openWindow(targetUrl);
        }
    })());
});
