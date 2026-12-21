// Firebase Web SDK (v11 modular) initialization for IPTV Firestore Free Tier + Google Auth
import { initializeApp } from "https://www.gstatic.com/firebasejs/11.6.1/firebase-app.js";
import {
  initializeFirestore,
  getFirestore,
  persistentLocalCache,
  persistentMultipleTabManager,
} from "https://www.gstatic.com/firebasejs/11.6.1/firebase-firestore.js";
import {
  getAuth,
  GoogleAuthProvider,
} from "https://www.gstatic.com/firebasejs/11.6.1/firebase-auth.js";

// Your web app's Firebase configuration
export const firebaseConfig = {
  apiKey: "AIzaSyDm5NYx8B6GjMKECP4BrYmgODp7IPX_usE",
  authDomain: "iptv-st.firebaseapp.com",
  projectId: "iptv-st",
  storageBucket: "iptv-st.firebasestorage.app",
  messagingSenderId: "626711999619",
  appId: "1:626711999619:web:1a38a014ac885dca0457b6",
};

// Initialize Firebase
export const app = initializeApp(firebaseConfig);

// Initialize Firebase Authentication with Google Provider
export const auth = getAuth(app);
export const googleProvider = new GoogleAuthProvider();
googleProvider.setCustomParameters({ prompt: "select_account" });

// Initialize Cloud Firestore with IndexedDB persistence to minimize free-tier reads
let dbInstance;
try {
  dbInstance = initializeFirestore(app, {
    localCache: persistentLocalCache({
      tabManager: persistentMultipleTabManager(),
    }),
  });
} catch (err) {
  console.warn("Falling back to default Firestore cache:", err);
  dbInstance = getFirestore(app);
}

export const db = dbInstance;
