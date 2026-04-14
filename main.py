from fastapi import FastAPI, File, UploadFile, HTTPException, Form, Depends
import PIL.Image
import tensorflow as tf
import joblib
import json
import numpy as np
import cv2
import io
import uvicorn
from fastapi.middleware.cors import CORSMiddleware
import os
from dotenv import load_dotenv
from pathlib import Path
import google.generativeai as genai

# تحديد مسار الملف بدقة (ده هيجيب مسار الملف الحالي ويضيف عليه .env)
env_path = Path('.') / '.env'
load_dotenv(dotenv_path=env_path)

# اختبار: لو طبع None يبقى لسه فيه مشكلة في القراءة
# سحب المفتاح
api_key = os.getenv("GEMINI_API_KEY")

if api_key:
    # استخدام .strip() مهم جداً هنا عشان ينظف المفتاح من أي زوائد
    genai.configure(api_key=api_key.strip())
else:
    print("❌ المفتاح مش مقروء من الـ .env")

if api_key:
    genai.configure(api_key=api_key)

# 2. كود ذكي لاكتشاف الموديل الشغال في حسابك فعلياً
def get_working_model():
    try:
        for m in genai.list_models():
            if 'generateContent' in m.supported_generation_methods:
                # بنرجع أول موديل شغال (زي gemini-1.5-flash أو gemini-pro)
                return m.name
    except Exception as e:
        print(f"Error listing models: {e}")
    return "models/gemini-1.5-flash" # Default لو فشل المسح

# تحديد الموديل النشط
active_model_name = get_working_model()
print(f"--- الموديل اللي هنستخدمه هو: {active_model_name} ---")
model = genai.GenerativeModel(active_model_name)


# استيراد الدوال من الملفات الأخرى اللي جهزناها
from database import connect_db, hash_password, check_password, save_prediction
from first_aid import get_first_aid
from hospital import find_hospital

app = FastAPI(title="Esafny AI Backend")

# --- 1. تحميل الموديلات عند تشغيل السيرفر ---
try:
    # تحميل موديل استخراج الميزات وموديل التصنيف (Ensemble)
    extractor = tf.keras.models.load_model("wound_extractor_model.h5")
    ensemble = joblib.load("wound_ensemble_model.pkl")
    
    # تحميل أسماء الفئات (Labels)
    with open("class_indices.json", 'r') as f:
        class_indices = json.load(f)
        # تحويل القيم لـ list عشان نقدر نوصل للاسم عن طريق الـ Index
        labels = list(class_indices.keys()) 
    print("--- Models and Labels Loaded Successfully ---")
except Exception as e:
    print(f"Error during initialization: {e}")

# --- 2. دالة معالجة الصورة والتوقع ---
def predict_logic(image_bytes):
    # تحويل بايتات الصورة إلى مصفوفة OpenCV
    nparr = np.frombuffer(image_bytes, np.uint8)
    img = cv2.imdecode(nparr, cv2.IMREAD_COLOR)
    
    # تغيير الحجم لـ 224x224 (المطلوب للموديل)
    img_res = cv2.resize(img, (224, 224))
    img_rgb = cv2.cvtColor(img_res, cv2.COLOR_BGR2RGB)
    
    # تجهيز الصورة للموديل (Preprocessing)
    x = np.expand_dims(img_rgb, axis=0)
    x = tf.keras.applications.efficientnet.preprocess_input(x.astype('float32'))
    
    # استخراج الميزات ثم التوقع باستخدام الـ Ensemble
    features = extractor.predict(x, verbose=0)
    prediction_proba = ensemble.predict_proba(features)[0]
    prediction_idx = np.argmax(prediction_proba)
    
    return labels[prediction_idx]

# --- 3. Endpoints المستخدمين (Auth) ---

@app.post("/register")
def register(name: str = Form(...), email: str = Form(...), password: str = Form(...)):
    db = connect_db()
    cursor = db.cursor()
    try:
        # تشفير الباسورد قبل الحفظ
        hashed_pw = hash_password(password)
        query = "INSERT INTO users (name, email, password) VALUES (%s, %s, %s)"
        cursor.execute(query, (name, email, hashed_pw))
        db.commit()
        return {"status": "success", "message": "User registered successfully"}
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=400, detail="Registration failed (Email might exist)")
    finally:
        cursor.close()
        db.close()

@app.post("/login")
def login(email: str = Form(...), password: str = Form(...)):
    db = connect_db()
    cursor = db.cursor(dictionary=True)
    cursor.execute("SELECT * FROM users WHERE email = %s", (email,))
    user = cursor.fetchone()
    db.close()
    
    if user and check_password(password, user['password']):
        return {
            "status": "success", 
            "user": {
                "id": user['id'],
                "name": user['name'],
                "email": user['email']
            }
        }
    else:
        raise HTTPException(status_code=401, detail="Invalid email or password")

# --- 4. Endpoint التوقع والإسعافات ---

@app.post("/predict")
async def predict(user_id: int = Form(...), file: UploadFile = File(...)):
    try:
        image_bytes = await file.read()
        
        # 1. التوقع
        injury_name = predict_logic(image_bytes)
        
        # 2. جلب خطوات الإسعافات والعلاج
        first_aid_info = get_first_aid(injury_name)
        
        # 3. حفظ العملية في قاعدة البيانات للـ History
        save_prediction(user_id, injury_name)
        
        return {
            "status": "success",
            "prediction": injury_name,
            "data": first_aid_info
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

# --- 5. Endpoint المستشفيات ---

@app.get("/find_hospitals")
def get_nearby_hospitals(lat: float, lng: float):
    # استدعاء الدالة من ملف hospital.py
    result = find_hospital(lat, lng)
    if result["status"] == "success":
        return result
    else:
        raise HTTPException(status_code=404, detail=result["message"])

# --- 6. الصفحة الرئيسية ---
@app.get("/")
def read_root():
    return {"project": "Esafny AI", "status": "Online"}


# 3. الـ Endpoint الخاص بالشات



@app.post("/chat")
async def chat_with_gemini(message: str = Form(...)):
    try:
        # 1. هنا بنجهز الـ Prompt اللي بيعرف Gemini دوره
        # ده بيتحط قبل سطر الـ generate_content
        medical_prompt = f"""
        أنت خبير إسعافات أولية في تطبيق "إسعفني". 
        وظيفتك مساعدة المستخدم في الحالات الطارئة فقط. 
        أجب باللغة العربية، بأسلوب نقاط واضحة، وبسرعة وبدقة طبية.
        سؤال المستخدم: {message}
        """

        # 2. بنبعت الـ medical_prompt المجهز بدل الـ message السادة
        response = model.generate_content(medical_prompt)
        
        return {
            "status": "success",
            "bot_response": response.text
        }
    except Exception as e:
        print(f"Chat Error: {str(e)}")
        raise HTTPException(status_code=500, detail=f"Gemini Error: {str(e)}") 
   

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"], # بيسمح لأي جهاز يكلم الباك إند
    allow_methods=["*"],
    allow_headers=["*"],
)
if __name__ == "__main__":
    # السطر ده بيخلي السيرفر يختار البورت المتاح أونلاين تلقائياً
    port = int(os.environ.get("PORT", 8000))
    uvicorn.run(app, host="0.0.0.0", port=port)
  

# ... الكود القديم بتاعك (FastAPI, CORSMiddleware, etc.) ...

@app.post("/upload-image")
async def upload_image(file: UploadFile = File(...)):
    try:
        # 1. قراءة محتوى الصورة المرفوعة
        request_object_content = await file.read()
        
        # 2. تحويل البيانات لصورة يفهمها Gemini باستخدام Pillow
        img = PIL.Image.open(io.BytesIO(request_object_content))

        # 3. إعداد موديل Gemini (تأكدي من استخدام الموديل اللي بيدعم الصور)
        model = genai.GenerativeModel('gemini-2.5-flash')
        
        # 4. إرسال الصورة للموديل مع تعليمات طبية واضحة
        prompt = (
            "أنت طبيب طوارئ خبير في الإسعافات الأولية. "
            "حلل الصورة المرفقة وأخبرني بالخطوات العاجلة اللازمة للمساعدة. "
            "إذا لم تكن الصورة مرتبطة بحالة طبية أو إصابة، أخبر المستخدم بلطف أن يرفع صورة لإصابة."
        )
        
        response = model.generate_content([prompt, img])

        # 5. إرجاع الرد للـ Frontend
        return {"status": "success", "bot_response": response.text}

    except Exception as e:
        print(f"Error: {str(e)}")
        return {"status": "error", "bot_response": "عذراً، حدث خطأ أثناء تحليل الصورة."}