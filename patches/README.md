# AITuberKit への変更手順(外部連携の発話セッションID)

ai-companion-bridge は「1つの応答を文単位に分割し、待ちなしで連続して `chat.delta` を送る」
方式(文単位ストリーミング)で発話します。この方式をそのまま動かすには、
AITuberKit 側に1つだけ小さな修正が必要です。

修正を加えずに動かすこともできます。`config.yaml` の `manager.pacing: true`
(ペーシングモード)を使ってください。後述の
[パッチなしで動かす場合](#パッチなしで動かす場合ペーシングモード) を参照してください。

> **なぜ .patch ファイルを同梱していないのか**
>
> AITuberKit は独自ライセンス(非商用は無償、商用は別途有償ライセンス)で提供されており、
> 本リポジトリの MIT ライセンスとは条件が異なります。`.patch` ファイルには差分の
> コンテキストとして AITuberKit の既存コードが含まれてしまうため、ライセンスの
> 混在を避ける目的で、**変更内容を文章と自作コードのみで説明する形式**にしています。
> 下記の手順で示すコードはすべて ai-companion-bridge 側で新規に書いたものです。

## 対象バージョン

**AITuberKit v2.57.0** で動作確認しています。他バージョンでの探し方は
[別バージョンでの適用](#別バージョンでの適用) を参照してください。

## 直す問題

AITuberKit の外部連携 WebSocket 受信処理は、`chat.delta` メッセージが届くたびに
`generateMessageId()` で**新しい発話セッションIDを発行**します。

その結果、`speakQueue.checkSessionId()` がセッションの切り替わりとみなし、
まだ再生していない音声キューを `clearQueue(true)` で破棄してしまいます。
ai-companion-bridge のように1回の応答で複数の delta を連続送信すると、
**最後の1文しか読み上げられません**。

内蔵 LLM 経路(`speechDispatcher`)は「1応答 = 1セッションID」で設計されているため、
外部連携経路も同じ設計に揃えれば解決します。

## 直し方の方針

`requestId → 発話セッションID` の対応表(Map)を保持し、**同一 `requestId` の delta には
同じ発話セッションIDを払い出す**ようにします。エントリは応答終端(`type === 'end'`)で
削除してメモリリークを防ぎます。`requestId` を持たないレガシーメッセージは従来どおり
メッセージごとに新規発行するため、後方互換性は保たれます。

変更は 1 ファイル・3 箇所だけです。

---

## 変更手順

### 対象ファイル

`src/features/chat/externalLinkageReceiver.ts`

### (a) セッションレジストリを新規追加する

このファイルには `createExternalSpeechLifecycle()` というファクトリ関数が定義され、
その直後に `lifecycle` という名前でモジュールレベルのインスタンスを生成している行が
あります。**その `lifecycle` の生成行の直後**に、以下のコードをそのまま挿入してください。

```ts
/**
 * 外部連携の発話セッションID管理（requestId単位）。
 * speechDispatcher（内蔵LLM経路）の「1応答=1セッションID」設計に合わせ、
 * 同一requestIdのdeltaには同じ発話セッションIDを払い出す。
 * メッセージごとに新規セッションIDを発行すると、speakQueue.checkSessionId が
 * セッション切り替えとみなして未再生キューを破棄してしまい、
 * 連続deltaの最後の文しか再生されない問題があった。
 * エントリは応答終端（type === 'end'）で削除してメモリリークを防ぐ。
 */
export const createExternalSpeechSessionRegistry = () => {
  const sessions = new Map<string, string>()

  return {
    getOrCreate: (requestId: string): string => {
      const existing = sessions.get(requestId)
      if (existing) return existing

      const sessionId = generateMessageId()
      sessions.set(requestId, sessionId)
      return sessionId
    },
    delete: (requestId: string) => sessions.delete(requestId),
    reset: () => sessions.clear(),
  }
}

const speechSessions = createExternalSpeechSessionRegistry()
```

`generateMessageId` は同ファイル内で既に import 済みのため、import 文の追加は不要です。

### (b) セッションIDの払い出しを requestId 基準にする

同じファイルの `handleReceiveTextFromWsFn` を探します。これは
`(text, role, emotion, type, image, requestId)` を引数に取る非同期関数を返す
カリー化された関数で、**その関数本体のほぼ先頭で `generateMessageId()` を呼んで
`sessionId` という定数に代入している行**があります(`text === null` の早期 return より
手前です)。

この 1 行を、以下に置き換えてください。

```ts
    // requestIdがある場合は同一requestIdのdeltaすべてで同じ発話セッションIDを
    // 使い回す（speakQueueの未再生キュー破棄を防ぐ）。
    // requestIdがないレガシーメッセージは従来どおりメッセージごとに新規発行。
    const sessionId = requestId
      ? speechSessions.getOrCreate(requestId)
      : generateMessageId()
```

### (c) 応答終端でレジストリのエントリを削除する

同じ `handleReceiveTextFromWsFn` の中に、応答の終端(`type === 'end'`)を処理する
ブロックがあります。目印は次のとおりです。

- `setTextBlockStarted(false)` を呼んでいる
- `chatProcessing: false` を設定している
- その直後に `if (requestId) { ... }` があり、その中で `lifecycle.get(requestId)` の
  `responseEnded` に `true` を代入している

この `if (requestId) {` ブロックの**先頭行**(`lifecycle.get(...)` を触る行の直前)に、
次の 1 行を追加してください。

```ts
          speechSessions.delete(requestId)
```

---

## 動作確認

```bash
cd aituber-kit
npm install
npm test -- handlers
```

本ディレクトリの [`handlers.session-id.test.ts.txt`](handlers.session-id.test.ts.txt) に、
この修正を検証するテストケース(3件)を置いています。これは ai-companion-bridge 側で
書き下ろしたコードなので自由に利用できます。

`src/__tests__/features/chat/handlers.test.ts` の
`handleReceiveTextFromWsFn` に関する `describe` ブロックの末尾(`processAIResponse` の
`describe` が始まる直前)に貼り付けると、既存のモック定義をそのまま利用できます。

検証内容:

1. 同一 `requestId` の連続 delta では同一の発話セッションIDが使われる
2. 異なる `requestId`、および終端後の delta では新しい発話セッションIDが使われる
3. `requestId` がないレガシーメッセージは従来どおりメッセージごとに新規発行する

修正後、`config.yaml` の `manager.pacing` は `false`(デフォルト)のままにします。

## 別バージョンでの適用

v2.57.0 以外では、周辺のコードが変わっている可能性があります。次の順で探してください。

```bash
cd aituber-kit
# 1. 対象ファイルの存在確認
ls src/features/chat/externalLinkageReceiver.ts

# 2. 変更箇所(b)の目印: generateMessageId を呼んで sessionId に入れている行
grep -n "generateMessageId" src/features/chat/externalLinkageReceiver.ts

# 3. 変更箇所(a)の目印: モジュールレベルの lifecycle インスタンス生成
grep -n "createExternalSpeechLifecycle" src/features/chat/externalLinkageReceiver.ts

# 4. 変更箇所(c)の目印: 応答終端処理
grep -n "responseEnded\|setTextBlockStarted" src/features/chat/externalLinkageReceiver.ts
```

ファイル名や関数名が変わっている場合は、
「外部連携の WebSocket 受信ハンドラで、発話ごとにセッションIDを発行して
`speakCharacter` に渡している箇所」を探してください。本質は
**「メッセージ単位で発行しているIDを requestId 単位に変える」**の 1 点だけです。

## パッチなしで動かす場合(ペーシングモード)

AITuberKit を無改造のまま使いたい場合は、`config.yaml` で次を設定します。

```yaml
manager:
  pacing: true
```

このモードでは、2つ目以降の `chat.delta` を送る前に、直前の delta の再生完了通知
`character.speech.done`(`speech.error` も同扱い)を待ちます。
未再生キューが破棄されないため、無改造でも全文が読み上げられます。

- デッドロック防止として「5秒 + 1文字あたり0.15秒(上限60秒)」のタイムアウトを持ち、
  通知が届かなくても次の delta を送ります。
- クライアント未接続のときはペーシングしません。
- トレードオフ: 文ごとに再生完了を待つため、発話全体の所要時間が長くなり、
  文と文の間に僅かな間が空きます。

検証は `tests/test_streaming_pacing.py`(`manager.pacing: true` の ai-companion-bridge を
起動した状態で実行)で行えます。

**AITuberKit を改変したくない場合・商用利用の予定がある場合は、こちらのモードを
選んでください。**

## ライセンス上の注意

**重要**: AITuberKit は独自ライセンスで提供されており、v2.0.0 以降は
非商用利用(個人利用・教育目的・非営利目的)のみ無償です。商用利用には別途
有償の商用ライセンスが必要です。

さらに AITuberKit のライセンス文書には、**商用ライセンスは本家の main ブランチに
含まれるコードにのみ適用される**という条項があります。したがって:

> **上記の変更を加えた AITuberKit は本家 main ブランチのコードではなくなるため、
> 商用ライセンスの適用範囲外になります。この変更手順は、非商用利用(個人利用・
> 教育目的・非営利目的)の範囲でのみ実施してください。**

商用利用の予定がある場合は、AITuberKit を無改造のまま使い、前述のペーシングモード
(`manager.pacing: true`)を選択してください。

本ディレクトリの文章および掲載しているコードは ai-companion-bridge の著作物であり、
リポジトリルートの MIT License が適用されます。ただし AITuberKit 本体の利用条件は
別であり、**利用者ご自身で[本家のライセンス](https://github.com/tegnike/aituber-kit/blob/main/LICENSE)
および[ライセンス解説](https://docs.aituberkit.com/guide/license.html)を必ず確認してください**。

## 本家への取り込みについて

この修正は外部連携モードの明確な不具合修正であり、後方互換性も保たれています。
本家に取り込まれれば、この手順自体が不要になります。上流への提案を歓迎します。
