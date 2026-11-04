import re

with open('C:/Users/X1 Yoga/Downloads/Forex bot/desk_runtime.py', 'r') as f:
    content = f.read()

old = '''    def _place_order(
        self,
        pair: PairSnapshot,
        analysis: PairAnalysis,
        account: AccountSnapshot,
        *,
        risk_percent: float,
        reward_risk: float,
        allow_live_orders: bool,
    ) -> str:
        if account.is_real:
            if not allow_live_orders or account.login is None:
                return "BLOCKED: live order submission requires authorization and a verified account login."
            if not hasattr(self.gateway, "place_live_buy"):
                return "BLOCKED: configured MT5 gateway does not support live order submission."
            place_order = (
                self.gateway.place_live_buy
                if analysis.signal == "BUY"
                else self.gateway.place_live_sell
            )
            return place_order(
                pair,
                analysis,
                risk_percent=risk_percent,
                reward_risk=reward_risk,
                live_authorized=allow_live_orders,
                expected_account_login=account.login,
            )
        place_order = (
            self.gateway.place_demo_buy
            if analysis.signal == "BUY"
            else self.gateway.place_demo_sell
        )
        result = place_order(
            pair,
            analysis,
            risk_percent=risk_percent,
            reward_risk=reward_risk,
        )
        if isinstance(result, TradeProjectionRequestResult):
            return result.summary()
        return result'''

new = '''    def _place_order(
        self,
        pair: PairSnapshot,
        analysis: PairAnalysis,
        account: AccountSnapshot,
        *,
        risk_percent: float,
        reward_risk: float,
        allow_live_orders: bool,
    ) -> str:
        if account.is_real:
            if not allow_live_orders or account.login is None:
                return "BLOCKED: live order submission requires authorization and a verified account login."
            if not hasattr(self.gateway, "place_live_buy"):
                return "BLOCKED: configured MT5 gateway does not support live order submission."
            place_order = (
                self.gateway.place_live_buy
                if analysis.signal == "BUY"
                else self.gateway.place_live_sell
            )
            result = place_order(
                pair,
                analysis,
                risk_percent=risk_percent,
                reward_risk=reward_risk,
                live_authorized=allow_live_orders,
                expected_account_login=account.login,
            )
            if isinstance(result, TradeProjectionRequestResult):
                return str(result.summary())
            return str(result)
        place_order = (
            self.gateway.place_demo_buy
            if analysis.signal == "BUY"
            else self.gateway.place_demo_sell
        )
        result = place_order(
            pair,
            analysis,
            risk_percent=risk_percent,
            reward_risk=reward_risk,
        )
        if isinstance(result, TradeProjectionRequestResult):
            return str(result.summary())
        return str(result)'''

if old in content:
    content = content.replace(old, new)
    with open('C:/Users/X1 Yoga/Downloads/Forex bot/desk_runtime.py', 'w') as f:
        f.write(content)
    print('Replaced successfully')
else:
    print('Could not find old text')
    import re
    match = re.search(r'def _place_order.*?(?=\n    def |\Z)', content, re.DOTALL)
    if match:
        print('Found _place_order:')
        print(match.group(0)[:500])
