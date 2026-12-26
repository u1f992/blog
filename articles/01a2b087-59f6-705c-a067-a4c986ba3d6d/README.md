## シークレットをlibsecretで管理する

GNOME Keyringの状態を問い合わせる。

```bash
busctl --user get-property org.freedesktop.secrets /org/freedesktop/secrets/collection/login org.freedesktop.Secret.Collection Locked
# b false - 解錠済み
# b true - 施錠中
```

<details>
<summary>systemctlを使わないなどbusctlがない場合（gdbus）</summary>

```bash
gdbus call --session --dest org.freedesktop.secrets --object-path /org/freedesktop/secrets/collection/login --method org.freedesktop.DBus.Properties.Get org.freedesktop.Secret.Collection Locked
# (<false>,) - 解錠済み
# (<true>,) - 施錠中
```

</details>

予め`keyring-unlock`という名前で解除を定義。

```bash
printf '%s\n' 'auth required pam_unix.so' 'auth optional pam_gnome_keyring.so' | sudo tee /etc/pam.d/keyring-unlock
```

解錠。

```bash
# sudo apt install pamtester
pamtester keyring-unlock "$USER" authenticate
```

<details>
<summary>施錠</summary>

```bash
secret-tool lock --collection=login
```

</details>

登録。SeahorseのGUIから登録すると「キーリング」「説明」「パスワード」しか入力欄がなく、secret-toolで取り出す固有の属性値（`name`）をつけられない。

```bash
# sudo apt install libsecret-tools
secret-tool store --label="foobar" name foobar
```

属性値の一覧を表示。

```bash
for p in $(busctl --user get-property org.freedesktop.secrets /org/freedesktop/secrets/collection/login org.freedesktop.Secret.Collection Items | grep -o '/org/[^"]*'); do
  busctl --user --json=short call org.freedesktop.secrets "$p" org.freedesktop.DBus.Properties GetAll s org.freedesktop.Secret.Item | jq -c '.data[0] | {label: .Label.data, attributes: .Attributes.data}'
done
# {"label":"foobar","attributes":{"name":"foobar","xdg:schema":"org.freedesktop.Secret.Generic"}}
```

<details>
<summary>busctlがない場合（gdbus）</summary>

```bash
for p in $(gdbus call --session --dest org.freedesktop.secrets --object-path /org/freedesktop/secrets/collection/login --method org.freedesktop.DBus.Properties.Get org.freedesktop.Secret.Collection Items | grep -o "/org/[^']*"); do
  echo "$(gdbus call --session --dest org.freedesktop.secrets --object-path "$p" --method org.freedesktop.DBus.Properties.Get org.freedesktop.Secret.Item Label) $(gdbus call --session --dest org.freedesktop.secrets --object-path "$p" --method org.freedesktop.DBus.Properties.Get org.freedesktop.Secret.Item Attributes)"
done
# (<'foobar'>,) (<{'name': 'foobar', 'xdg:schema': 'org.freedesktop.Secret.Generic'}>,)
```

</details>

取り出し。

```bash
FOOBAR="$(secret-tool lookup name foobar)"
```

環境変数に反映。

```
export FOOBAR
```

![](./libsecret_gnome_keyring_seahorse_architecture_neutral.svg)
