#!/bin/bash
# AntBrowser(节点) 自动订阅编排：健康检查 → prep → drive
# 用法: ./scripts/ant_auto_subscribe.sh <account_id>
#
# 前提（2026-12-02 起，不再需要 SSH -R 借道）:
#   1. 隧道正常：systemctl status ant-node-tunnel，curl http://172.19.0.1:19876/api/health
#      返回 {"ok":true}。空回复 = 节点桌面上的 AntBrowser 没启动（坑1）。
#   2. 节点 IP 已在 1024proxy 白名单：实例直接用租来的埃及出口（坑23）。
#
# 后台跑：nohup ./scripts/ant_auto_subscribe.sh <id> > /tmp/ant-sub-<id>.log 2>&1 < /dev/null &
# （必须带 < /dev/null，否则 ssh 会话会被后台进程的管道挂住——坑20）
set -u
ID="${1:?用法: ant_auto_subscribe.sh <account_id>}"
ROOT=/opt/turb-gpt-free-register
LOGDIR="$ROOT/logs/ant-auto-$ID"
API="http://172.19.0.1:19876"
mkdir -p "$LOGDIR"

echo "== [1/3] 节点健康检查（$API）"
HEALTH=$(curl -sS -m 10 "$API/api/health" 2>&1)
echo "   $HEALTH"
case "$HEALTH" in
  *'"ok":true'*) ;;
  *)
    echo "节点不可用：隧道挂了（systemctl status ant-node-tunnel），"
    echo "或节点桌面上没人登录、AntBrowser 没启动（坑1）。"
    exit 1;;
esac

echo "== [2/3] prep（领码/租出口/选卡）"
# 可选的环境变量（透传进容器；也可以写进 .env）：
#   ANT_SUBSCRIBE_IGNORE_SLOT=1       离整点槽不足 12 分钟时强制启动
#   ANT_SUBSCRIBE_CARD_TAIL=9516      优先用这张卡
#   ANT_SUBSCRIBE_EXCLUDE_TAILS=5290,1022  这些卡这次不用（含换卡重试）
#   ANT_SUBSCRIBE_ATTACH=<profileId>  drive 接到节点上已在跑的实例（有登录态就不再登录）
#   ANT_SUBSCRIBE_BROWSER_LOGIN=1     跳过协议 cookie 注入，直接走浏览器登录链再付款
PASS=()
for v in ANT_SUBSCRIBE_IGNORE_SLOT ANT_SUBSCRIBE_CARD_TAIL ANT_SUBSCRIBE_EXCLUDE_TAILS ANT_SUBSCRIBE_ATTACH ANT_SUBSCRIBE_BROWSER_LOGIN; do
  [ -n "${!v:-}" ] && PASS+=(-e "$v=${!v}")
done
docker exec -w /app ${PASS[@]+"${PASS[@]}"} turb-gpt-free-register \
  python core/ant_subscribe.py prep "$ID" || exit 1

echo "== [3/3] drive（登录→提链→填卡→提交→记账）"
# 上一次的 drive.log 先挪走，免得和新日志混在一起看错
[ -f "$LOGDIR/drive.log" ] && mv "$LOGDIR/drive.log" "$LOGDIR/drive.$(date +%Y%m%d-%H%M%S).log"
docker exec -w /app ${PASS[@]+"${PASS[@]}"} turb-gpt-free-register python core/ant_subscribe.py drive "$ID" 2>&1 | tee "$LOGDIR/drive.log"
RC=${PIPESTATUS[0]}
case "$RC" in
  0) echo "完成：订阅成功" ;;
  1) echo "失败：未扣款，优惠码已退回池子（现场截图在 $LOGDIR）" ;;
  2) echo "前置条件不满足（没码/没出口/没卡或 state 过期），未扣款" ;;
  3) echo "提交后结果未知：不退码不记账，请到 VCC 后台核对卡扣款（现场截图在 $LOGDIR）" ;;
  4) echo "页面报成功但套餐没生效：登记已回滚、码已退回，请到 VCC 后台核对卡扣款（现场截图在 $LOGDIR）" ;;
  5) echo "确认支付时优惠码被拒（offer can't be applied）：未扣款，码已退回池子；疑似该账号不符合优惠条件，建议人工看一下（现场截图在 $LOGDIR）" ;;
  *) echo "异常退出 rc=$RC" ;;
esac
exit "$RC"
