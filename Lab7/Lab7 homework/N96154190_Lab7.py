import numpy as np
from sklearn.metrics import accuracy_score
from sklearn.model_selection import train_test_split
from sklearn.preprocessing import StandardScaler
from sklearn.linear_model import LogisticRegression

# 1. 讀取原始資料
data = np.loadtxt("Bank_Customer.csv", skiprows=1,
                  dtype=str, delimiter=',')

# 2. 非數值型資料轉換成數值型
# Country: France=(0,0), Germany=(1,0), Spain=(0,1)
country = np.column_stack((
    (data[:, 2] == "Germany").astype(float),
    (data[:, 2] == "Spain").astype(float)
))

# Gender: Female=1, Male=0
gender = (data[:, 3] == "Female").astype(float).reshape(-1, 1)

# 3. 去除無意義的 customer_id
# 選擇其餘的數值型特徵
numeric = data[:, [1, 4, 5, 6, 7, 8, 9, 10]].astype(float)

# 合併特徵資料
x = np.column_stack((numeric, country, gender))

# churn 為預測目標
y = data[:, 11].astype(int)

# 4. 切割訓練與測試資料
x_train, x_test, y_train, y_test = train_test_split(
    x, y, test_size=0.2, random_state=42, stratify=y
)

# 5. 標準化特徵
scaler = StandardScaler()
x_train = scaler.fit_transform(x_train)
x_test = scaler.transform(x_test)

# 6. 儲存前處理資料
# 使用訓練集計算的標準化參數轉換完整資料
pre_data = np.column_stack((scaler.transform(x), y))
np.savetxt("Bank_Customer_Preprocessed.csv",
           pre_data, delimiter=",", fmt="%.6f")

# 7. 建立 Logistic Regression 分類器
clf = LogisticRegression()

# 使用訓練集訓練分類器
clf.fit(x_train, y_train)

# 使用測試集預測
pred = clf.predict(x_test)

# 8. 顯示預測準確率
print(str(accuracy_score(pred, y_test) * 100) + "% ")

print("Training data:", x_train.shape)
print("Testing data:", x_test.shape)
print("Preprocessed data:", pre_data.shape)
