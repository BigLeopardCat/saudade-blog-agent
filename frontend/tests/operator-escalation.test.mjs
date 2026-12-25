import test from 'node:test';
import assert from 'node:assert/strict';

import '../public/live2d-widgets/chat-protocol.js';

const { decode } = globalThis.__waifuChatProtocol;

test('protocol decodes operator_escalation client_action and tool progress phases', () => {
    const startEv = decode({
        event: 'tool_start',
        data: JSON.stringify({ tool: 'request_operator_decision' }),
    });
    assert.equal(startEv.type, 'progress');
    assert.equal(startEv.phase, 'running');
    assert.match(String(startEv.data), /向运营官发起异步协作/);

    const endEv = decode({
        event: 'tool_end',
        data: JSON.stringify({ tool: 'request_operator_decision', status: 'success' }),
    });
    assert.equal(endEv.type, 'progress');
    assert.equal(endEv.phase, 'done');

    const errEv = decode({
        event: 'tool_end',
        data: JSON.stringify({ tool: 'ops_memory', status: 'error' }),
    });
    assert.equal(errEv.type, 'progress');
    assert.equal(errEv.phase, 'error');

    const escEv = decode({
        event: 'client_action',
        data: JSON.stringify({
            action: 'operator_escalation',
            case_id: 88,
            category: 'quota_adjust',
            requested_action: '临时加额',
            status: 'pending',
            degraded_to_manual: false,
        }),
    });
    assert.equal(escEv.type, 'client_action');
    assert.equal(escEv.data.action, 'operator_escalation');
    assert.equal(escEv.data.case_id, 88);
});
