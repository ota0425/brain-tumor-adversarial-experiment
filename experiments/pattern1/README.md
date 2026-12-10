# パターン1：Feature Squeezingと敵対的学習の比較

既存のMobileNetV2分類器を出発点に、2つの防御要素の寄与を調べる実験です。
旧MICAD実験のファイルは変更せず、専用の出力先を使います。A6の完全再現ではありません。

## Colabでの実行

1. このディレクトリと、リポジトリ直下の `pattern1_ablation_colab.ipynb` をGitHubへpushする。
2. GitHub上のノートブックをColabで開き、GPUランタイムを選ぶ。
3. Driveを接続する際は、既存のMRIモデルとデータを保存しているGoogleアカウントを選ぶ。
4. 最初は `MODE = "smoke"` のまま、上からすべて実行する。
5. 動作を確認したら `MODE = "full"` に変更し、新しい `RUN_ID` で実行する。


### Colab標準パッケージとの競合を避ける仕組み

ノートブックの準備セルは、Colab標準のパッケージを削除・ダウングレードしません。
`/content/pattern1_tf220` に独立したPython環境を作り、TensorFlow 2.20とGPU用依存ライブラリをそこだけにインストールします。
Google Driveの接続・結果表示はColab標準環境、Configの読み込み・学習・評価は専用環境で実行します。
初回は追加のダウンロードが必要ですが、準備完了後のセッション再起動は不要です。
以前の版で標準環境のパッケージを削除した場合は、一度ランタイムを削除して、新しいGPUランタイムから実行してください。
Drive上のデータやモデルはそのまま利用できます。

設定の変更は設定セルの `CONFIG_OVERRIDES` に辞書で指定します。例えば `{'unfreeze_backbone_layers': 20}` です。
専用環境のPythonは `EXPERIMENT_PYTHON`、プロセス環境は `EXPERIMENT_ENV` に保持し、すべての実験ステージで共通に使います。
環境作成には標準のvenvと、pipの `--python` オプションを使います。Colab側でensurepipがなくても作成できる方式です。
参考：[Pythonのvenv](https://docs.python.org/3/library/venv.html)、[pipで別のPython環境を管理する方法](https://pip.pypa.io/en/stable/topics/python-option/)。

初期入力は次の2つです。Drive内で読み込むため、毎回アップロードし直す必要はありません。

```text
MyDrive/ThammasatResearch/dataset/archive.zip
MyDrive/ThammasatResearch/models/classifier_seed42.keras
```

保存先は `MyDrive/ThammasatResearch/pattern1/<MODE>_<RUN_ID>/` です。
ノートブックの設定セルで変更できます。GitHubにはコード・ノートブックを置き、モデル・MRI・結果はDriveに保存します。

## 主な4条件と追加の参考条件

| 条件ID | 学習 | 推論時のFeature Squeezing |
|---|---|---|
| clean | 同じ初期分類器に通常学習を追加 | なし |
| clean_fs | cleanと同じ重み | あり |
| adversarial | 同じ初期分類器に敵対的学習を追加 | なし |
| adversarial_fs | adversarialと同じ重み | あり |

`original_reference` は保存済みの分類器そのものを使う追加の参考条件です。
敵対的学習の効果は原則として `clean` と `adversarial` の間で比較します。
通常学習側にも同じ回数の追加学習を行うことで、追加学習量だけによる改善と区別します。

- 両学習枝は同じ初期重み、画像、順序、epoch数、optimizer、更新回数で開始します。
- 通常学習枝も同じ画像の2回のforwardで損失を計算し、計算する画像数をそろえます。
- 敵対的学習はその時点の分類器を攻撃するonline方式です。初期設定ではFGSMとPGDをバッチごとに交互に使います。
- 無攻撃画像と攻撃画像を50:50の損失重みで学習します。正解ラベルは元画像のラベルです。
- 初期設定は既存実験と同様にMobileNetV2本体を固定し、分類ヘッドを更新します。これは全層の敵対的学習ではありません。
- 本体も更新する追加実験は `unfreeze_backbone_layers` を例として20に変更します。通常学習側・敵対的学習側の両方へ同じ設定が適用されます。Batch Normalizationは固定します。設定変更時は新しいRUN_IDを使います。
- データ拡張・Dropoutは既存モデルのtraining時の処理を使います。攻撃生成と推論はtraining=Falseです。
- 全epochで無攻撃とPGD攻撃の検証用正解率を計算し、その平均が最大のcheckpointを選びます。テスト結果で選び直しません。
- Feature Squeezingは推論時に「4-bitへの丸め → Gaussianぼかし（3×3、sigma=0.8）」の順で適用します。学習時にも適用するA6の手順を厳密に再現したものではありません。

## 初期設定

| 設定 | smoke | full |
|---|---|---|
| 使用画像上限：train / val / test | 64 / 32 / 32 | 全件 |
| 追加epoch数 | 1 | 10 |
| バッチサイズ | 8 | 32 |
| 学習用ε | 4 | 4 |
| 学習用PGD | 3回、α=1 | 10回、α=1 |
| 評価用ε | 2 | 1, 2, 4, 8 |
| 評価用PGD | 3回、1初期値 | 10 / 40回、3初期値 |

すべてのε・αは **0〜255の入力画素値スケール**です。ε=4は正規化スケールで4/255に相当します。
従来の検知実験のε=0.01などとは異なる実験設定です。A6のεと値だけで直接比較しないでください。
設定値は初期案であり、既に最適だと確認されたものではありません。

## データ分割・重複画像

- 元アーカイブのSHA-256と初期モデルのSHA-256を確認してから処理します。
- 元の分類器で使った分割に合わせ、Trainingをseed=42で4,480 train / 1,120 valへ分けます。実験seedを変更しても、この元分割は固定します。
- smokeもこの分割を作った後に各クラスから均等に近い数を取り出します。
- Testingは元々1,600枚ですが、過去の画素監査で確認したTrainingとの重複100枚を既定で除外します。したがってfullのテストは1,500枚です。
- `known_test_duplicates.csv` は既存監査 `zenodo_upload/results/pixel_leakage_scan.csv` のconfirmed_duplicate=Trueの100件から作成した一覧です。新たな類似度判定ではありません。
- 元監査CSVのSHA-256は `duplicate_audit_provenance.json` に記載しています。
- 全1,600枚での比較を別途行うには `exclude_known_test_duplicates=False` とし、別RUN_IDを使います。
- 除外後の正解率は、従来の1,600枚での81.94%とは分母が異なります。
- 使用画像一覧を `splits.json` に保存します。患者単位の独立性や、他の重複・加工画像の問題が解消したという意味ではありません。

## 攻撃の評価を2種類に分ける

**common_transfer：同じ攻撃画像での比較**

元の保存済み分類器に対して攻撃を作り、その全く同じ画像を5条件へ入力します。
攻撃画像の条件をそろえた前処理・分類器の比較であり、防御を知る攻撃者への頑健性の証明ではありません。
攻撃画像の巨大ファイルは保存せず、同じバッチを各条件に渡して予測結果だけを保存します。

**adaptive：各防御全体を狙う攻撃**

各条件の実際の「前処理 → 分類器」を狙ってFGSM・PGDを生成します。
丸め処理の勾配がゼロになる問題を避けるため、FSありではBPDAを用い、
「丸めだけを恒等写像で近似」「前処理全体を恒等写像で近似」の2通りの逆伝播を試します。
どちらもforwardでは本来の丸めとGaussianぼかしを実行します。
各画像について反復途中・初期値・近似方法をまたいで攻撃成功を保持します。
候補には無攻撃の入力とFGSMも含むため、PGDで一度見つけた誤分類が後の反復で消えない設計です。
FGSMの評価も元入力とFGSM候補のうち悪い方を保持するため、単純にFGSM出力だけを分類した値とは区別します。
これは限定したPGD/BPDA評価であり、あらゆる適応攻撃に対する安全性を保証しません。

## 指標と保存ファイル

正解率の分母は評価画像すべてです。以前の検知器評価と違い、攻撃成功画像だけに限定しません。
accuracy、macro-F1、クラス別recall/F1、混同行列、攻撃前に正解だった画像の誤分類数を記録します。
しきい値やFPR・TPRを求める実験ではありません。

```text
<run>/
├─ config.json / manifest.json   設定・コードと入力のhash・Gitコミット・環境
├─ splits.json                  使用画像一覧
├─ training/
│  ├─ clean/epoch_001/...        モデル・optimizerを含むepochごとの保存
│  └─ adversarial/epoch_001/...
├─ evaluation/<task>/
│  ├─ metrics.json              分母・混同行列・指標
│  └─ predictions.csv           画像ごとの正解と予測
├─ summary.csv
├─ accuracy_common_transfer.png
└─ accuracy_adaptive.png
```

同じRUN_IDでは、完了したepochや評価を検証してからスキップします。
epoch途中の中断は、そのepochの最初から再開します。設定・コードが変わると同じRUN_IDでは停止します。
環境・GPUの変更をまたぐビット単位の再現性まで保証するものではありません。
fullはsmokeと別のフォルダになります。smokeの数値を研究結果として使わないでください。
本実験の計算時間は未測定です。まずsmokeと少ない評価設定で所要時間を確認してください。

## ローカル検証

TensorFlow 2.20の環境で次を実行できます。小さな人工モデルで攻撃・BPDA・保存再開・指標計算を検証します。

```bash
python -m unittest discover -s experiments/pattern1/tests -v
```

MRI全件を用いるGPU学習はColabで実施します。ローカルのテスト合格と、Colabでの本実験完了は区別します。

作成時の確認（2026年12月10日）：TensorFlow 2.20.0のCPU環境で10件のテストが合格しました。
人工データで通常学習・敵対的学習・全評価・集計まで実行し、epoch途中の中断後にoptimizerの更新回数を引き継いで再開できることを確認しました。
保存済みの実際の分類器でも、FSなし／ありの攻撃生成と、分類ヘッドの追加学習1ステップが実行できました。
元モデルのSHA-256は変わっていません。Colab上でのsmoke実行と全MRIによる本実験は未実施です。

## 方法の参考

- [A6：敵対的学習とFeature Squeezing](https://doi.org/10.1038/s41598-025-00890-x)
- [TensorFlowのFGSM解説](https://www.tensorflow.org/tutorials/generative/adversarial_fgsm)
- [Athalyeら：前処理による勾配マスキングとBPDA](https://proceedings.mlr.press/v80/athalye18a.html)
