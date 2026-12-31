/*
 * JavaScript HTML 5 Worker for BOOTH
 */

// import needed resources
importScripts("js/underscore-min.js");

importScripts("js/jscrypto/jsbn.js",
	      "js/jscrypto/jsbn2.js",
	      "js/jscrypto/sjcl.js",
	      "js/jscrypto/class.js",
	      "js/jscrypto/bigint.js",
	      "js/jscrypto/random.js",
	      "js/jscrypto/elgamal.js",
	      "js/jscrypto/sha1.js",
	      "js/jscrypto/sha2.js",
	      "js/jscrypto/helios.js");

try {
    importScripts("js/ec-crypto.js");
} catch (e) {
    // Legacy integer-group elections work without BigInt / ec-crypto.js.
}

var console = {
    'log' : function(msg) {
    	self.postMessage({'type':'log','msg':msg});
    }
};

var ELECTION = null;

function do_setup(message) {
    console.log("setting up worker");

    var parsed = JSON.parse(message.election);
    if (parsed && parsed.curve) {
        if (typeof HELIOS_EC === 'undefined') {
            throw new Error("Elliptic-curve crypto library failed to load in worker");
        }
        ELECTION = HELIOS_EC.Election.fromJSONString(message.election);
    } else {
        ELECTION = HELIOS.Election.fromJSONString(message.election);
    }
}

function do_encrypt(message) {
    console.log("encrypting answer for question " + ELECTION.questions[message.q_num]);

    var encrypted_answer;
    if (ELECTION.isEC) {
        encrypted_answer = new HELIOS_EC.EncryptedAnswer(
            ELECTION.questions[message.q_num], message.answer, ELECTION.public_key, null, ELECTION.get_hash(), message.q_num
        );
    } else {
        encrypted_answer = new HELIOS.EncryptedAnswer(ELECTION.questions[message.q_num], message.answer, ELECTION.public_key);
    }

    console.log("done encrypting");

    // send the result back
    self.postMessage({
	    'type': 'result',
      'q_num': message.q_num,
		  'encrypted_answer': encrypted_answer.toJSONObject(true),
		  'id':message.id
		});
}

// receive either
// a) an election and an integer position of the question
// that this worker will be used to encrypt
// {'type': 'setup', 'election': election_json}
//
// b) an answer that needs encrypting
// {'type': 'encrypt', 'q_num': 2, 'id': id, 'answer': answer_json}
//
self.onmessage = function(event) {
    // dispatch to method
    if (event.data.type === "setup") {
        do_setup(event.data);
	} else if (event.data.type === "encrypt") {
        do_encrypt(event.data);
    }
};
