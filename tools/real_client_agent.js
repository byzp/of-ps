'use strict';

function extraApi(name, ret, args) {
  const address = mod.findExportByName(name);
  if (!address) throw new Error('Required IL2CPP export unavailable: ' + name);
  return new NativeFunction(address, ret, args);
}
const objectGetClass = extraApi('il2cpp_object_get_class', 'pointer', ['pointer']);
const extraClassName = extraApi('il2cpp_class_get_name', 'pointer', ['pointer']);
const fieldFind = extraApi('il2cpp_class_get_field_from_name', 'pointer', ['pointer', 'pointer']);
const fieldSet = extraApi('il2cpp_field_set_value', 'void', ['pointer', 'pointer', 'pointer']);
const methodFlags = extraApi('il2cpp_method_get_flags', 'uint', ['pointer', 'pointer']);

const networkSystem = klass('Inutan', 'NetworkSystem');
const netSessionClass = klass('Inutan.Network', 'NetSession');
const isConnected = method(networkSystem, 'IsConnected', 0);
const sendMessage = method(netSessionClass, 'SendMessage', 1);
let networkObserved = false;
Interceptor.attach(isConnected.code, {onEnter() { networkObserved = true; }});
Interceptor.attach(sendMessage.code, {onEnter(args) {
  networkObserved = true;
  if (!cfg.reconnect) return;
  try {
    const message = args[2];
    const messageClass = objectGetClass(message);
    if (extraClassName(messageClass).readUtf8String() !== 'PlayerLoginReq') return;
    const field = fieldFind(messageClass, utf8('isReconnect_'));
    if (field.isNull()) throw new Error('PlayerLoginReq.isReconnect field unavailable');
    const value = Memory.alloc(1);
    value.writeU8(1);
    fieldSet(message, field, value);
    send({event: 'real-client-reconnect-flag-set'});
  } catch (error) {
    send({event: 'adapter-error', message: String(error)});
  }
}});

const loginSystem = klass('Inutan', 'UILoginSystem');
let loginSystemSelf = ptr(0);
let gatewayStarted = false;
const requestRegion = method(loginSystem, 'RequestRegionInfo', 0);
const sdkLoginDone = method(loginSystem, 'OnSDKLoginDone', 0);
const loginGateway = method(loginSystem, 'OnLoginGateWay', 0);
const invokeLoginGateway = new NativeFunction(loginGateway.code, 'void', ['pointer', 'pointer']);
const quickInstance = method(quick, 'getInstance', 0);
const invokeQuickInstance = new NativeFunction(quickInstance.code, 'pointer', ['pointer', 'pointer']);
let forceLoginStarted = false;
function forceLoginOnce() {
  if (gatewayStarted || forceLoginStarted) return;
  const instance = invokeQuickInstance(ptr(0), quickInstance.info);
  if (instance.isNull()) {
    send({event: 'real-client-force-login-waiting-instance'});
    return;
  }
  forceLoginStarted = true;
  invokeSuccess(instance, uid, name, token, remaining, success.info);
  send({event: 'real-client-force-login'});
}
Interceptor.attach(requestRegion.code, {onEnter(args) { loginSystemSelf = args[0]; }, onLeave() {
  if (cfg.forceLogin) forceLoginOnce();
}});
Interceptor.attach(sdkLoginDone.code, {onLeave() {
  if (!gatewayStarted && !loginSystemSelf.isNull()) {
    gatewayStarted = true;
    send({event: 'real-client-enter-game'});
    invokeLoginGateway(loginSystemSelf, loginGateway.info);
  }
}});

rpc.exports = {
  status: function() {
    return {networkObserved: networkObserved, uid: cfg.uid};
  },
  quit: function() {
    const application = klass('UnityEngine', 'Application');
    const quit = method(application, 'Quit', 0);
    const isStatic = (methodFlags(quit.info, ptr(0)) & 0x10) !== 0;
    const invoke = new NativeFunction(quit.code, 'void', ['pointer', 'pointer']);
    invoke(isStatic ? ptr(0) : ptr(0), quit.info);
    return 'quit-requested';
  },
};
send({event: 'real-client-agent-ready'});
