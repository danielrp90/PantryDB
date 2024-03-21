import pyodbc
import datetime

class DBConnection:
    def __init__(self):
        drivers = pyodbc.drivers()
        self.cnxn = None
        if drivers:
            driver_name = drivers[0]
            self.conn_string = f"DRIVER={driver_name};SERVER=DESKTOP-L2VHU0E;DATABASE=PantryDB;UID=DESKTOP-L2VHU0E\danp9;Trusted_Connection=Yes"

    def connect(self):
        self.cnxn = pyodbc.connect(self.conn_string)
        return self.cnxn

    def close(self):
        if self.cnxn:
            self.cnxn.close()
            return self.cnxn

class TableTimestamps:
    def __init__(self, db_connection):
        self.db_connection = db_connection

    def read_table(self, table_name):
        cursor = self.db_connection.cnxn.cursor()
        cursor.execute("""
            SELECT * FROM ListUpdates
            WHERE TableName = ?;
        """, table_name)
        results = cursor.fetchall()
        return results

    def create_table(self, table_name, last_updated):
        cursor = self.db_connection.cnxn.cursor()
        cursor.execute("""
            INSERT INTO ListUpdates (TableName, LastUpdated)
            VALUES (?, ?);
        """, table_name, last_updated)
        self.db_connection.cnxn.commit()
        return True if cursor.rowcount > 0 else False
    
    def safe_create_table(self, table_name, last_updated):
        if len(self.read_table(table_name)) == 0:
            return self.create_table(table_name, last_updated)
        else:
            return False

    def update_table(self, table_name, last_updated):
        cursor = self.db_connection.cnxn.cursor()
        cursor.execute("""
            UPDATE ListUpdates
            SET LastUpdated = ?
            WHERE TableName = ?;
        """, last_updated, table_name)
        self.db_connection.cnxn.commit()
        return cursor.rowcount

    def delete_table(self, table_name):
        cursor = self.db_connection.cnxn.cursor()
        cursor.execute("""
            DELETE FROM ListUpdates
            WHERE TableName = ?;
        """, table_name)
        self.db_connection.cnxn.commit()
        if cursor.rowcount > 0:
            return True
        else:
            return False

    def should_update(self, table_name, given_timestamp):
        result = self.read_table(table_name)
        if result:
            last_updated = result[0][1]
            given_timestamp = datetime.datetime.strptime(given_timestamp, '%Y-%m-%d %H:%M:%S')
            return last_updated < given_timestamp
        else:
            return True
    
    def safe_update_table(self, table_name, last_updated):
        if len(self.read_table(table_name)) == 0:
            return self.create_table(table_name, last_updated)
        else:
            if self.should_update(table_name, last_updated):
                updated = self.update_table(table_name, last_updated)
                updated = True if self.update_table(table_name, last_updated) > 0 else False
                return updated
            else:
                return False

class TableListManger():
    def __init__(self, db_connection, table_name):
        self.db_connection = db_connection
        self.table_name = table_name

    def read_item(self, Simple_ID=None, Product_ID=None, Category=None, Description=None, Price=None, Size=None, Stock=None, Price_Per_Size=None, Quantity=None):
        cursor = self.db_connection.cnxn.cursor()
        params = {
            'Simple_ID': Simple_ID,
            'Product_ID': Product_ID,
            'Category': Category,
            'Description': Description,
            'Price': Price,
            'Size': Size,
            'Stock': Stock,
            'Price_Per_Size': Price_Per_Size,
            'Quantity': Quantity
        }
        for key, value in params.items():
            if value is not None:
                cursor.execute(f"SELECT * FROM {self.table_name} WHERE {key} = ?;", value)
                results = cursor.fetchall()
                return results
        cursor.execute(f"SELECT * FROM {self.table_name};")
        results = cursor.fetchall()
        return results

    def create_item(self, Simple_ID, Product_ID=None, Category=None, Description=None, Price=None, Size=None, Stock=None, Price_Per_Size=None, Quantity=1):
        cursor = self.db_connection.cnxn.cursor()
        cursor.execute(f"""
            INSERT INTO {self.table_name} (Simple_ID, Product_ID, Category, Description, Price, Size, Stock, Price_Per_Size, Quantity)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?);
        """, Simple_ID, Product_ID, Category, Description, Price, Size, Stock, Price_Per_Size, Quantity)
        self.db_connection.cnxn.commit()
        return True if cursor.rowcount > 0 else False

    def update_item(self, Simple_ID, Product_ID=None, Category=None, Description=None, Price=None, Size=None, Stock=None, Price_Per_Size=None, Quantity=None):
        cursor = self.db_connection.cnxn.cursor()
        current_item = self.read_item(Simple_ID)
        current_item = dict(zip([col[0] for col in current_item[0].cursor_description], current_item[0]))
        if Product_ID is None:
            Product_ID = current_item['Product_ID']
        if Category is None:
            Category = str(current_item['Category'])
        if Description is None:
            Description = current_item['Description']
        if Price is None:
            Price = current_item['Price']
        if Size is None:
            Size = current_item['Size']
        if Stock is None:
            Stock = current_item['Stock']
        if Price_Per_Size is None:
            Price_Per_Size = current_item['Price_Per_Size']
        if Quantity is None:
            Quantity = current_item['Quantity']
        try:
            if current_item['Quantity'] <= Quantity:
                Quantity = int(Quantity) + 1
        except:
            Quantity =1
            
        cursor.execute(f"""
            UPDATE {self.table_name}
            SET Product_ID = ?,
                Category = ?,
                Description = ?,
                Price = ?,
                Size = ?,
                Stock = ?,
                Price_Per_Size = ?,
                Quantity = ?
            WHERE Simple_ID = ?;
        """, Product_ID, Category, Description, Price, Size, Stock, Price_Per_Size, Quantity, Simple_ID)

        self.db_connection.cnxn.commit()
        return cursor.rowcount

    def delete_item(self, Simple_ID):
        cursor = self.db_connection.cnxn.cursor()
        cursor.execute(f"""
            DELETE FROM {self.table_name}
            WHERE Simple_ID = ?;
        """, Simple_ID)
        self.db_connection.cnxn.commit()
        if cursor.rowcount > 0:
            return True
        else:
            return False

    def safe_delete_item(self, Simple_ID):
        try:
            current_item = self.read_item(Simple_ID)
            current_item = dict(zip([col[0] for col in current_item[0].cursor_description], current_item[0]))

            Quantity = current_item['Quantity']
        except IndexError:
            return True

        if Quantity <= 1:
            return self.delete_item(Simple_ID)
        else:
            return self.update_item(Simple_ID, Quantity=Quantity - 1)

    def safe_insert(self, Simple_ID, Product_ID=None, Category=None, Description=None, Price=None, Size=None, Stock=None, Price_Per_Size=None, Quantity=None):
        existing_item = self.read_item(Simple_ID=Simple_ID)
        if len(existing_item) > 0:
            return self.update_item(Simple_ID, Product_ID, Category, Description, Price, Size, Stock, Price_Per_Size, Quantity)
        else:
            return self.create_item(Simple_ID, Product_ID, Category, Description, Price, Size, Stock, Price_Per_Size, Quantity=1)
        
    def clear_table(self, table_name):
        cursor = self.db_connection.cnxn.cursor()
        cursor.execute(f"DELETE FROM {table_name};")
        self.db_connection.cnxn.commit()
        if cursor.rowcount > 0:
            return True
        else:
            return False
if __name__ == '__main__':
    db = DBConnection()
    db.connect()
    Plm = TableListManger(db, "PantryList")
    Glm = TableListManger(db, "GroceryList")
    Tsm = TableTimestamps(db)
    # print(Lum.safe_update_table("Grocery List", datetime.datetime(2024, 3, 13, 13, 19, 42)))
    item = {
        'simple_id': 'milk',
        'Product ID': None,
        'Category': "['Natural & Organic', 'Dairy'],",
        'Description': 'Simple Truth Organic® Whole Milk',
        'Price': 3.99,
        'Size': '1/2 gal',
        'Stock': 'HIGH',
        'Price/Size': 0.06234375
    }

    # Add the item to the PantryList table
    Plm.safe_insert(
        item['simple_id'],
        item['Product ID'],
        item['Category'],
        item['Description'],
        item['Price'],
        item['Size'],
        item['Stock'],
        item['Price/Size']
    )
    Plm.safe_delete_item("milk")
    db.close()
